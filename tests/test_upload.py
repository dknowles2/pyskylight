"""Tests for AWS SigV4 signing and the 3-step media upload flow."""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pyskylight import ApiError, Skylight, TokenAuth
from pyskylight.upload import build_s3_put_url, sigv4_sign


def _independent_sig(
    method: str,
    canonical_uri: str,
    canonical_qs: str,
    signed_map: dict[str, str],
    body: bytes,
    secret_key: str,
    date_stamp: str,
    amz_date: str,
    region: str,
) -> str:
    payload_hash = hashlib.sha256(body).hexdigest()
    keys = sorted(signed_map)
    canonical_headers = "".join(f"{k}:{signed_map[k]}\n" for k in keys)
    signed_headers = ";".join(keys)
    creq = "\n".join(
        [method, canonical_uri, canonical_qs, canonical_headers, signed_headers, payload_hash]
    )
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    sts = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(creq.encode()).hexdigest()]
    )
    k_date = hmac.new(f"AWS4{secret_key}".encode(), date_stamp.encode(), hashlib.sha256).digest()
    k_reg = hmac.new(k_date, region.encode(), hashlib.sha256).digest()
    k_svc = hmac.new(k_reg, b"s3", hashlib.sha256).digest()
    k_sign = hmac.new(k_svc, b"aws4_request", hashlib.sha256).digest()
    return hmac.new(k_sign, sts.encode(), hashlib.sha256).hexdigest()


def test_build_s3_put_url_valid_and_invalid():
    url = build_s3_put_url("skylight-uploads", "us-east-1", "uploads/123/photo.jpg")
    assert url == (
        "https://skylight-uploads.s3.us-east-1.amazonaws.com/uploads/123/photo.jpg?x-id=PutObject"
    )
    for bad in (
        ("BAD_BUCKET", "us-east-1", "a/b.jpg"),
        ("a..b", "us-east-1", "a/b.jpg"),
        ("ab", "us-east-1", "a/b.jpg"),
        ("valid-bucket", "US_EAST_1", "a/b.jpg"),
        ("valid-bucket", "us-east-1", "/leading.jpg"),
        ("valid-bucket", "us-east-1", "a/../b.jpg"),
        ("valid-bucket", "us-east-1", "a/   /b.jpg"),
        ("valid-bucket", "us-east-1", "a/b?x=1"),
        ("valid-bucket", "us-east-1", "a/b#frag"),
        ("valid-bucket", "us-east-1", "a/\nb.jpg"),
        ("valid-bucket", "us-east-1", ""),
    ):
        with pytest.raises(ValueError):
            build_s3_put_url(*bad)


def test_sigv4_sign_known_answer_and_canonicalization():
    body = b"fake-jpeg-bytes"
    # Includes uppercase host, default port :443, userinfo, lowercase %2f, bare %,
    # encoded unreserved %7e, pre-encoded query param, unsorted query params,
    # whitespace in Content-Type, and a spoofed Host header.
    url = (
        "https://u:p@SKYLIGHT-UPLOADS.s3.us-east-1.amazonaws.com:443"
        "/a%2fb/100%25/a%7eb/100%.jpg?z=1&prefix=a%20b"
    )
    headers = sigv4_sign(
        "PUT",
        url,
        {
            "content-type": "  image/jpeg;   charset=utf-8  ",
            "Host": "evil.example",
            "X-Custom": "1",
        },
        body,
        access_key="ASIAEXAMPLE",
        secret_key="secret-key",
        session_token="session-tok",
        region="us-east-1",
        now=datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC),
    )
    assert "Host" not in headers
    assert headers["Content-Type"] == "image/jpeg; charset=utf-8"
    assert headers["X-Custom"] == "1"

    expected_sig = _independent_sig(
        "PUT",
        "/a%2Fb/100%25/a~b/100%25.jpg",
        "prefix=a%20b&z=1",
        {
            "amz-sdk-invocation-id": headers["amz-sdk-invocation-id"],
            "amz-sdk-request": "attempt=1; max=3",
            "content-type": "image/jpeg; charset=utf-8",
            "host": "skylight-uploads.s3.us-east-1.amazonaws.com",
            "if-none-match": "*",
            "x-amz-content-sha256": hashlib.sha256(body).hexdigest(),
            "x-amz-date": "20261229T120000Z",
            "x-amz-security-token": "session-tok",
            "x-amz-user-agent": headers["x-amz-user-agent"],
        },
        body,
        "secret-key",
        "20261229",
        "20261229T120000Z",
        "us-east-1",
    )
    assert headers["Authorization"].endswith(f"Signature={expected_sig}")

    with pytest.raises(ValueError, match="no host"):
        sigv4_sign("PUT", "/no-host", {}, b"x", "a", "b", "c")
    with pytest.raises(ValueError, match="control characters"):
        sigv4_sign(
            "PUT",
            "https://b.s3.us-east-1.amazonaws.com/k",
            {"Content-Type": "a\nb"},
            b"x",
            "a",
            "b",
            "c",
        )


async def test_upload_media_end_to_end(api, monkeypatch):
    s3_requests: list[tuple[str, dict[str, str], bytes]] = []
    s3_app = web.Application()

    async def put_object(request: web.Request) -> web.Response:
        body = await request.read()
        s3_requests.append(
            (request.path_qs, {k.lower(): v for k, v in request.headers.items()}, body)
        )
        return web.Response(status=200, headers={"ETag": '"deadbeef1234"'})

    s3_app.router.add_put("/{tail:.*}", put_object)
    s3_server = TestServer(s3_app, host="localhost")
    await s3_server.start_server()
    try:
        s3_base = str(s3_server.make_url("")).rstrip("/")

        def local_url(bucket: str, region: str, key: str) -> str:
            build_s3_put_url(bucket, region, key)
            return f"{s3_base}/{key}?x-id=PutObject"

        monkeypatch.setattr("pyskylight.client.build_s3_put_url", local_url)
        api.queue(
            {
                "data": {
                    "bucket": "skylight-uploads",
                    "region": "us-east-1",
                    "key_prefix": "uploads/42/",
                    "credentials": {
                        "access_key_id": "ASIA123",
                        "secret_access_key": "secret",
                        "session_token": "tok",
                    },
                }
            }
        )
        api.queue({"data": {"message_ids": [999]}})

        async with Skylight(TokenAuth("t"), base_url=api.url) as client:
            result = await client.upload_media(
                ["5455113"],
                b"hello-image",
                ".JPG",
                " image/jpeg ",
                caption="Beach day",
            )

        assert result == {"data": {"message_ids": [999]}}
        assert len(s3_requests) == 1
        path_qs, s3_headers, s3_body = s3_requests[0]
        assert path_qs.startswith("/uploads/42/")
        assert path_qs.endswith(".jpg?x-id=PutObject")
        assert s3_body == b"hello-image"
        assert s3_headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert s3_headers["content-type"] == "image/jpeg"
        assert s3_headers["if-none-match"] == "*"

        notify_req = api.requests[-1]
        assert notify_req.method == "POST"
        assert notify_req.path == "/api/messages/uploads"
        assert notify_req.body["frame_ids"] == ["5455113"]
        assert notify_req.body["caption"] == "Beach day"
        assert notify_req.body["ext"] == "jpg"
        assert notify_req.body["file_upload"]["bucket"] == "skylight-uploads"
        assert notify_req.body["file_upload"]["etag"] == '"deadbeef1234"'
    finally:
        await s3_server.close()


@pytest.mark.parametrize(
    ("s3_status", "s3_headers", "match"),
    [
        (403, {}, "S3 upload failed"),
        (307, {"Location": "https://evil.example/steal"}, "S3 upload failed"),
        (200, {}, "etag must be a string"),
        (200, {"ETag": '"   "'}, "invalid ETag"),
        (200, {"ETag": 'W/"abc"'}, "weak ETag"),
    ],
)
async def test_upload_media_s3_errors(api, monkeypatch, s3_status, s3_headers, match):
    s3_app = web.Application()

    async def put_object(request: web.Request) -> web.Response:
        return web.Response(status=s3_status, headers=s3_headers, text="error")

    s3_app.router.add_put("/{tail:.*}", put_object)
    s3_server = TestServer(s3_app, host="localhost")
    await s3_server.start_server()
    try:
        s3_base = str(s3_server.make_url("")).rstrip("/")
        monkeypatch.setattr(
            "pyskylight.client.build_s3_put_url",
            lambda b, r, k: f"{s3_base}/{k}?x-id=PutObject",
        )
        api.queue(
            {
                "data": {
                    "bucket": "skylight-uploads",
                    "region": "us-east-1",
                    "key_prefix": "uploads/42",
                    "credentials": {
                        "access_key_id": "ASIA123",
                        "secret_access_key": "secret",
                        "session_token": "tok",
                    },
                }
            }
        )
        async with Skylight(TokenAuth("t"), base_url=api.url) as client:
            with pytest.raises(ApiError, match=match):
                await client.upload_media(["5455113"], b"img", "png", "image/png")
    finally:
        await s3_server.close()


@pytest.mark.parametrize(
    "bad_data",
    [
        {
            "bucket": "BAD",
            "region": "us-east-1",
            "key_prefix": "uploads/1",
            "credentials": {"access_key_id": "a", "secret_access_key": "b", "session_token": "c"},
        },
        {
            "bucket": "valid-bucket",
            "region": "BAD",
            "key_prefix": "uploads/1",
            "credentials": {"access_key_id": "a", "secret_access_key": "b", "session_token": "c"},
        },
        {
            "bucket": "valid-bucket",
            "region": "us-east-1",
            "key_prefix": "/leading/",
            "credentials": {"access_key_id": "a", "secret_access_key": "b", "session_token": "c"},
        },
        {
            "bucket": "valid-bucket",
            "region": "us-east-1",
            "key_prefix": "   ",
            "credentials": {"access_key_id": "a", "secret_access_key": "b", "session_token": "c"},
        },
        {
            "bucket": "valid-bucket",
            "region": "us-east-1",
            "key_prefix": "uploads/../evil",
            "credentials": {"access_key_id": "a", "secret_access_key": "b", "session_token": "c"},
        },
        {
            "bucket": "valid-bucket",
            "region": "us-east-1",
            "key_prefix": None,
            "credentials": {"access_key_id": "a", "secret_access_key": "b", "session_token": "c"},
        },
        {
            "bucket": "valid-bucket",
            "region": "us-east-1",
            "key_prefix": "uploads/1",
            "credentials": {
                "access_key_id": "a\nb",
                "secret_access_key": "b",
                "session_token": "c",
            },
        },
    ],
)
async def test_upload_media_rejects_malformed_credentials(api, bad_data):
    api.queue({"data": bad_data})
    async with Skylight(TokenAuth("t"), base_url=api.url) as client:
        with pytest.raises(ApiError, match="malformed"):
            await client.upload_media(["1"], b"img", "png", "image/png")


async def test_upload_media_and_notify_reject_bad_args(api):
    async with Skylight(TokenAuth("t"), base_url=api.url) as client:
        for args, match in [
            (("1", b"img", "png", "image/png"), "sequence of frame ids"),
            (([], b"img", "png", "image/png"), "non-empty sequence"),
            (([None], b"img", "png", "image/png"), "string or int"),
            (([0], b"img", "png", "image/png"), "must be positive"),
            (([-1], b"img", "png", "image/png"), "must be positive"),
            (([True], b"img", "png", "image/png"), "string or int"),
            ((["  "], b"img", "png", "image/png"), "must not be blank"),
            ((["1"], b"", "png", "image/png"), "non-empty bytes"),
            ((["1"], b"img", "../jpg", "image/jpeg"), "invalid media file extension"),
            ((["1"], b"img", "png", "  "), "content_type must not be blank"),
            ((["1"], b"img", "png", "image/png\r\nX: 1"), "control characters"),
        ]:
            with pytest.raises(ValueError, match=match):
                await client.upload_media(*args)

        for bad_etag, match in [
            ('""', "invalid ETag"),
            ('"   "', "invalid ETag"),
            ('W/"abc"', "weak ETag"),
            ('a"b', "invalid ETag"),
        ]:
            with pytest.raises(ValueError, match=match):
                await client.notify_media_upload(["1"], "bucket", "k", bad_etag, "png")
        with pytest.raises(ValueError, match="sequence of frame ids"):
            await client.notify_media_upload("1", "bucket", "k", "abc", "png")
        with pytest.raises(ValueError, match="invalid media file extension"):
            await client.notify_media_upload(["1"], "bucket", "k", "abc", "bad/ext")
