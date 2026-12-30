"""AWS SigV4 signing for Skylight's S3 media uploads.

Skylight issues short-lived S3 credentials via
:meth:`~pyskylight.client.Skylight.get_cloud_upload_credentials`, and uploads
are PUT directly to the S3 bucket. Skylight's bucket policy requires signing
``amz-sdk-invocation-id``, ``amz-sdk-request``, ``if-none-match``, and
``x-amz-user-agent`` in addition to the standard SigV4 headers; omitting any of
them causes S3 to return ``403 AccessDenied``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import quote, unquote, urlsplit

__all__ = ["build_s3_put_url", "sigv4_sign"]

_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")
_PCT_OR_CHAR_RE = re.compile(r"%([0-9A-Fa-f]{2})|(.)", re.DOTALL)
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")
_AWS_USER_AGENT = (
    "aws-sdk-js/3.928.0 ua/2.1 os/Windows lang/js "
    "md/browser#Firefox_unknown api/s3#3.928.0 m/a,b,E,e"
)


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _validate_s3_key(key: str) -> str:
    if not key or key.startswith("/") or _has_control_chars(key):
        raise ValueError(f"invalid S3 object key: {key!r}")
    if "?" in key or "#" in key:
        raise ValueError(f"S3 object key must not contain '?' or '#': {key!r}")
    segments = key.split("/")
    if any(not seg.strip() or seg in (".", "..") for seg in segments):
        raise ValueError(f"S3 object key contains unsafe path segment: {key!r}")
    return key


def _canonical_segment(segment: str) -> str:
    """Canonicalize one URI path segment for AWS SigV4.

    Valid ``%XX`` escapes are decoded if they represent an unreserved ASCII byte
    and uppercased otherwise; literal ``%`` and non-unreserved characters are
    percent-encoded with uppercase hex.
    """

    def _replace(match: re.Match[str]) -> str:
        hex_digits = match.group(1)
        if hex_digits is not None:
            byte = int(hex_digits, 16)
            ch = chr(byte)
            if ch in _UNRESERVED:
                return ch
            return f"%{hex_digits.upper()}"
        ch = match.group(2)
        if ch in _UNRESERVED:
            return ch
        return quote(ch, safe="")

    return _PCT_OR_CHAR_RE.sub(_replace, segment)


def _canonical_host(url: str) -> str:
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"URL has no host: {url!r}")
    host = hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    if port is not None and port != default_port:
        return f"{host}:{port}"
    return host


def build_s3_put_url(bucket: str, region: str, key: str) -> str:
    """Build a virtual-hosted-style S3 PutObject URL after validating all parts."""
    if not isinstance(bucket, str) or not _BUCKET_RE.fullmatch(bucket) or ".." in bucket:
        raise ValueError(f"invalid S3 bucket name: {bucket!r}")
    if not isinstance(region, str) or not _REGION_RE.fullmatch(region):
        raise ValueError(f"invalid AWS region: {region!r}")
    if not isinstance(key, str):
        raise ValueError(f"invalid S3 object key: {key!r}")
    _validate_s3_key(key)
    encoded_key = "/".join(quote(seg, safe="-_.~") for seg in key.split("/"))
    return f"https://{bucket}.s3.{region}.amazonaws.com/{encoded_key}?x-id=PutObject"


def sigv4_sign(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    access_key: str,
    secret_key: str,
    session_token: str,
    *,
    region: str = "us-east-1",
    service: str = "s3",
    now: datetime | None = None,
) -> dict[str, str]:
    """Sign an S3 request with AWS SigV4 and return the complete headers dict."""
    parsed = urlsplit(url)
    host = _canonical_host(url)
    raw_path = parsed.path or "/"
    canonical_uri = "/".join(_canonical_segment(seg) for seg in raw_path.split("/"))

    timestamp = (now or datetime.now(UTC)).astimezone(UTC)
    amz_date = timestamp.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = timestamp.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    invocation_id = str(uuid.uuid4())

    raw_content_type = "application/octet-stream"
    for k, v in headers.items():
        if k.lower() == "content-type":
            raw_content_type = v
            break
    if _has_control_chars(raw_content_type):
        raise ValueError("content-type must not contain control characters")
    content_type = re.sub(r" +", " ", raw_content_type.strip())
    if not content_type:
        content_type = "application/octet-stream"

    to_sign: dict[str, str] = {
        "amz-sdk-invocation-id": invocation_id,
        "amz-sdk-request": "attempt=1; max=3",
        "content-type": content_type,
        "host": host,
        "if-none-match": "*",
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "x-amz-security-token": session_token,
        "x-amz-user-agent": _AWS_USER_AGENT,
    }
    signed_keys = sorted(to_sign)
    canonical_headers = "".join(f"{k}:{to_sign[k]}\n" for k in signed_keys)
    signed_headers_str = ";".join(signed_keys)

    if parsed.query:
        pairs = []
        for part in parsed.query.split("&"):
            if not part:
                continue
            k, _, v = part.partition("=")
            pairs.append((quote(unquote(k), safe="-_.~"), quote(unquote(v), safe="-_.~")))
        pairs.sort()
        canonical_qs = "&".join(f"{k}={v}" for k, v in pairs)
    else:
        canonical_qs = ""

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_qs,
            canonical_headers,
            signed_headers_str,
            payload_hash,
        ]
    )
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    signing_key = _hmac(
        _hmac(
            _hmac(_hmac(f"AWS4{secret_key}".encode(), date_stamp), region),
            service,
        ),
        "aws4_request",
    )
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    managed = {
        "authorization",
        "host",
        "amz-sdk-invocation-id",
        "amz-sdk-request",
        "content-type",
        "if-none-match",
        "x-amz-content-sha256",
        "x-amz-date",
        "x-amz-security-token",
        "x-amz-user-agent",
    }
    out = {k: v for k, v in headers.items() if k.lower() not in managed}
    out.update(
        {
            "Content-Type": content_type,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
                f"SignedHeaders={signed_headers_str}, Signature={signature}"
            ),
            "amz-sdk-invocation-id": invocation_id,
            "amz-sdk-request": "attempt=1; max=3",
            "if-none-match": "*",
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "x-amz-security-token": session_token,
            "x-amz-user-agent": _AWS_USER_AGENT,
        }
    )
    return out
