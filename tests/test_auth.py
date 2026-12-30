"""Tests for the OAuth and PKCE login flow, with a fake authentication server."""

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pyskylight.auth import (
    Auth,
    PasswordAuth,
    RefreshTokenAuth,
    TokenAuth,
    _csrf_token,
    _has_control_chars,
    _pkce_pair,
    authorize_url,
    exchange_authorization_code,
    exchange_refresh_token,
    extract_code,
    pkce_pair,
)
from pyskylight.const import REDIRECT_URI
from pyskylight.exceptions import AuthenticationError
from pyskylight.models import Token

EMAIL = "me@example.com"
PASSWORD = "hunter2"
CSRF = "csrf-token-value"
AUTH_CODE = "auth-code-value"

LOGIN_PAGE = f"""<!DOCTYPE html>
<html><head>
<meta name="csrf-param" content="authenticity_token">
<meta name="csrf-token" content="{CSRF}">
</head><body><form></form></body></html>
"""


def _jar() -> aiohttp.CookieJar:
    """Return a cookie jar that works with a test server on `localhost`.

    aiohttp < 3.10 does not store cookies for a host name that has no dot. The
    login flow needs the session cookie, so it would fail. The real host name has
    dots, so the default jar works in production.
    """
    return aiohttp.CookieJar(unsafe=True)


def _challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def make_app(*, password: str = PASSWORD) -> web.Application:
    """Create a small fake of the Skylight login server (Rails and Doorkeeper)."""
    app = web.Application()
    state: dict[str, str] = {}

    async def authorize(request: web.Request) -> web.StreamResponse:
        if request.query:
            state["query"] = urlencode(dict(request.query))
            state["state"] = request.query.get("state", "")
            state["challenge"] = request.query.get("code_challenge", "")
        if request.cookies.get("skylightcloud_session") == "authed":
            params = urlencode({"code": AUTH_CODE, "state": state["state"]})
            raise web.HTTPFound(f"{REDIRECT_URI}?{params}")
        response = web.HTTPFound(f"/auth/session/new?{state['query']}")
        response.set_cookie("skylightcloud_session", "anonymous")
        raise response

    async def login_form(request: web.Request) -> web.Response:
        return web.Response(text=LOGIN_PAGE, content_type="text/html")

    async def submit(request: web.Request) -> web.StreamResponse:
        form = await request.post()
        if form.get("authenticity_token") != CSRF:
            raise web.HTTPForbidden(text="invalid authenticity token")
        if form.get("email") != EMAIL or form.get("password") != password:
            # If the credentials are wrong, Rails shows the form again.
            return web.Response(text=LOGIN_PAGE, content_type="text/html")
        response = web.HTTPFound(f"/oauth/authorize?{state['query']}")
        response.set_cookie("skylightcloud_session", "authed")
        raise response

    async def token(request: web.Request) -> web.Response:
        form = await request.post()
        if form.get("grant_type") == "refresh_token":
            if form.get("refresh_token") != "refresh-1":
                return web.json_response({"error": "invalid_grant"}, status=401)
            return web.json_response(
                {
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "expires_in": 7200,
                    "token_type": "Bearer",
                }
            )
        if form.get("code") != AUTH_CODE:
            return web.json_response({"error": "invalid_grant"}, status=400)
        verifier = str(form.get("code_verifier", ""))
        if _challenge_for(verifier) != state["challenge"]:
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response(
            {
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        )

    app.router.add_get("/oauth/authorize", authorize)
    app.router.add_get("/auth/session/new", login_form)
    app.router.add_post("/auth/session", submit)
    app.router.add_post("/oauth/token", token)
    return app


@pytest.fixture
async def auth_url():
    server = TestServer(make_app(), host="localhost")
    await server.start_server()
    try:
        yield str(server.make_url("")).rstrip("/")
    finally:
        await server.close()


def test_pkce_pair_matches_s256():
    verifier, challenge = _pkce_pair()
    assert _challenge_for(verifier) == challenge
    assert "=" not in verifier and "=" not in challenge


def test_csrf_token_parsing():
    assert _csrf_token(LOGIN_PAGE) == CSRF
    with pytest.raises(AuthenticationError):
        _csrf_token("<html><head></head></html>")


async def test_login_returns_token(auth_url):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, cookie_jar=_jar()) as auth:
        assert await auth.access_token() == "access-1"
        assert auth.token is not None
        assert auth.token.refresh_token == "refresh-1"
        assert auth.token.expires_at is not None
        # A second call uses the same token and does not log in again.
        assert await auth.access_token() == "access-1"


async def test_refresh_uses_refresh_token(auth_url):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, cookie_jar=_jar()) as auth:
        await auth.access_token()
        assert await auth.refresh() == "access-2"


async def test_refresh_falls_back_to_login(auth_url):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, cookie_jar=_jar()) as auth:
        await auth.access_token()
        object.__setattr__(auth.token, "refresh_token", "bogus")
        assert await auth.refresh() == "access-1"


async def test_bad_password_raises(auth_url):
    async with PasswordAuth(EMAIL, "wrong", base_url=auth_url, cookie_jar=_jar()) as auth:
        with pytest.raises(AuthenticationError, match="authorization code"):
            await auth.access_token()


async def test_token_auth_cannot_refresh():
    auth = TokenAuth("abc")
    assert await auth.access_token() == "abc"
    with pytest.raises(AuthenticationError):
        await auth.refresh()


# --- token lifecycle ---------------------------------------------------------


async def test_expiring_token_is_refreshed_before_use(auth_url):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, cookie_jar=_jar()) as auth:
        await auth.access_token()
        # The token expires soon, so the next call must get a new one. If not,
        # the token could expire during a request.
        object.__setattr__(auth.token, "expires_at", datetime.now(UTC) + timedelta(seconds=5))
        assert await auth.access_token() == "access-2"


async def test_token_without_expiry_is_reused(auth_url):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, cookie_jar=_jar()) as auth:
        await auth.access_token()
        object.__setattr__(auth.token, "expires_at", None)
        assert await auth.access_token() == "access-1"


async def test_revoke_clears_the_token(auth_url):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, cookie_jar=_jar()) as auth:
        await auth.access_token()
        await auth.revoke()
        assert auth.token is None
        # A second revoke does nothing and does not raise an error.
        await auth.revoke()


async def test_revoke_before_login_is_a_noop(auth_url):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, cookie_jar=_jar()) as auth:
        await auth.revoke()
        assert auth.token is None


async def test_supplied_session_is_not_closed(auth_url):
    async with aiohttp.ClientSession() as session:
        auth = PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, session=session, cookie_jar=_jar())
        await auth.access_token()
        await auth.close()
        assert not session.closed


async def test_closed_supplied_session_falls_back_to_a_fresh_login(auth_url):
    # The refresh request uses the supplied session, but the login uses its own
    # private session. Thus, if the supplied session is closed, the refresh fails
    # and PasswordAuth logs in again.
    session = aiohttp.ClientSession()
    await session.close()
    auth = PasswordAuth(EMAIL, PASSWORD, base_url=auth_url, session=session, cookie_jar=_jar())
    assert await auth.access_token() == "access-1"
    assert await auth.refresh() == "access-1"


async def test_base_auth_refresh_defaults_to_current_token():
    class Static(Auth):
        async def access_token(self) -> str:
            return "static"

    auth = Static()
    assert await auth.refresh() == "static"
    await auth.close()


def test_token_is_expired_without_expiry():
    assert Token(access_token="a").is_expired is False


# --- login flow failures -----------------------------------------------------


@pytest.fixture
async def broken_server_url(request):
    """A server on which the login fails in a specific way."""
    app = web.Application()
    mode = request.param

    async def authorize(req):
        if mode == "no_location":
            return web.Response(status=302)  # a redirect with no Location
        if mode == "loop":
            raise web.HTTPFound("/oauth/authorize?again=1")
        if mode == "denied":
            raise web.HTTPFound(f"{REDIRECT_URI}?error=access_denied")
        if mode == "no_code":
            raise web.HTTPFound(f"{REDIRECT_URI}?state=whatever")
        if mode == "bad_state":
            raise web.HTTPFound(f"{REDIRECT_URI}?code=abc&state=not-the-state-we-sent")
        if mode == "no_csrf":
            return web.Response(text="<html><head></head></html>", content_type="text/html")
        if mode == "off_origin":
            raise web.HTTPFound("https://evil.example/auth/session/new")
        if mode == "ctrl_location":
            return web.Response(status=302, headers={"Location": "/auth/session/new\t?x=1"})
        if mode == "ctrl_redirect_uri":
            return web.Response(
                status=302,
                headers={"Location": f"{REDIRECT_URI}\t?code=abc&state={req.query.get('state')}"},
            )
        if mode == "prefix_spoof":
            raise web.HTTPFound(f"{REDIRECT_URI}.evil.com?code=abc&state={req.query.get('state')}")
        if mode == "bad_url":
            return web.Response(status=302, headers={"Location": "https://[::1"})
        raise AssertionError(mode)

    app.router.add_get("/oauth/authorize", authorize)
    server = TestServer(app, host="localhost")
    await server.start_server()
    try:
        yield str(server.make_url("")).rstrip("/")
    finally:
        await server.close()


@pytest.mark.parametrize(
    ("broken_server_url", "message"),
    [
        ("no_location", "without a Location"),
        ("loop", "too many redirects"),
        ("denied", "access_denied"),
        ("no_code", "no authorization code"),
        ("bad_state", "state mismatch"),
        ("no_csrf", "CSRF token"),
        ("off_origin", "off Skylight"),
        ("ctrl_location", "control characters"),
        ("ctrl_redirect_uri", "control characters"),
        ("prefix_spoof", "off Skylight"),
        ("bad_url", "unparseable URL"),
    ],
    indirect=["broken_server_url"],
)
async def test_login_failures_are_reported(broken_server_url, message):
    async with PasswordAuth(EMAIL, PASSWORD, base_url=broken_server_url, cookie_jar=_jar()) as auth:
        with pytest.raises(AuthenticationError, match=message):
            await auth.access_token()


@pytest.fixture
async def bad_token_endpoint_url(request):
    """A server on which the login works but the token request fails."""
    app = web.Application()
    mode = request.param

    async def authorize(req):
        raise web.HTTPFound(f"{REDIRECT_URI}?code={AUTH_CODE}&state={req.query.get('state', '')}")

    async def token(req):
        if mode == "error_json":
            return web.json_response(
                {"error": "invalid_grant", "error_description": "code expired"}, status=400
            )
        if mode == "not_json":
            return web.Response(text="<html>gateway error</html>", content_type="text/html")
        if mode == "no_token":
            return web.json_response({"token_type": "Bearer"})
        raise AssertionError(mode)

    app.router.add_get("/oauth/authorize", authorize)
    app.router.add_post("/oauth/token", token)
    server = TestServer(app, host="localhost")
    await server.start_server()
    try:
        yield str(server.make_url("")).rstrip("/")
    finally:
        await server.close()


@pytest.mark.parametrize(
    ("bad_token_endpoint_url", "message"),
    [
        ("error_json", "code expired"),
        ("not_json", "HTTP 200"),
        ("no_token", "no access_token"),
    ],
    indirect=["bad_token_endpoint_url"],
)
async def test_token_exchange_failures_are_reported(bad_token_endpoint_url, message):
    async with PasswordAuth(
        EMAIL, PASSWORD, base_url=bad_token_endpoint_url, cookie_jar=_jar()
    ) as auth:
        with pytest.raises(AuthenticationError, match=message):
            await auth.access_token()


async def test_token_without_expires_in_has_no_expiry():
    app = web.Application()

    async def authorize(req):
        raise web.HTTPFound(f"{REDIRECT_URI}?code={AUTH_CODE}&state={req.query.get('state', '')}")

    async def token(req):
        return web.json_response({"access_token": "no-expiry"})

    app.router.add_get("/oauth/authorize", authorize)
    app.router.add_post("/oauth/token", token)
    server = TestServer(app, host="localhost")
    await server.start_server()
    try:
        url = str(server.make_url("")).rstrip("/")
        async with PasswordAuth(EMAIL, PASSWORD, base_url=url, cookie_jar=_jar()) as auth:
            assert await auth.access_token() == "no-expiry"
            assert auth.token.expires_at is None
            assert auth.token.token_type == "Bearer"
    finally:
        await server.close()


def test_authorize_url_and_extract_code():
    verifier, challenge = pkce_pair()
    assert _challenge_for(verifier) == challenge
    url = authorize_url(challenge, state="xyz", base_url="https://example.test/")
    assert url.startswith("https://example.test/oauth/authorize?")
    assert f"code_challenge={challenge}" in url
    assert "state=xyz" in url
    assert "prompt=login" in url

    no_state = authorize_url(challenge)
    assert "state=" not in no_state

    assert extract_code("") is None
    assert extract_code("   ") is None
    assert extract_code("abc123") == "abc123"
    assert extract_code("code=abc123") == "abc123"
    assert extract_code("CODE=abc123") == "abc123"
    assert extract_code("code=") is None
    assert extract_code("code=abc123&state=xyz") == "abc123"
    assert extract_code("?code=abc123&state=xyz") == "abc123"
    assert extract_code("state=xyz&code=abc123") == "abc123"
    assert extract_code("code=abc%2B123") == "abc+123"
    assert extract_code("ourskylight.com/welcome?code=abc123&state=xyz") == "abc123"
    assert extract_code(f"{REDIRECT_URI}?code=%20%20") is None
    assert extract_code(f"{REDIRECT_URI}?code=xyz&state=1") == "xyz"
    assert extract_code("/welcome?code=xyz") == "xyz"
    assert extract_code(f"{REDIRECT_URI}?state=1") is None
    assert extract_code("https://[::1") is None

    for ch in ("\x00", "\x01", "\x0b", "\x0c", "\t", "\r", "\n", "\x7f"):
        assert _has_control_chars(f"/ok{ch}x") is True
    assert _has_control_chars("/auth/session/new?x=1") is False


async def test_follow_preserves_post_body_on_307():
    app = web.Application()
    state: dict[str, str] = {}
    posted: list[dict[str, str]] = []

    async def authorize(req: web.Request) -> web.StreamResponse:
        state["state"] = req.query.get("state", "")
        state["challenge"] = req.query.get("code_challenge", "")
        raise web.HTTPFound("/auth/session/new")

    async def login_form(req: web.Request) -> web.Response:
        return web.Response(text=LOGIN_PAGE, content_type="text/html")

    async def submit_307(req: web.Request) -> web.StreamResponse:
        raise web.HTTPTemporaryRedirect("/auth/session/final")

    async def submit_final(req: web.Request) -> web.StreamResponse:
        form = dict(await req.post())
        posted.append(form)
        if form.get("email") != EMAIL or form.get("password") != PASSWORD:
            return web.Response(status=400, text="missing body")
        params = urlencode({"code": AUTH_CODE, "state": state["state"]})
        raise web.HTTPFound(f"{REDIRECT_URI}?{params}")

    async def token(req: web.Request) -> web.Response:
        return web.json_response({"access_token": "tok-307", "expires_in": True})

    app.router.add_get("/oauth/authorize", authorize)
    app.router.add_get("/auth/session/new", login_form)
    app.router.add_post("/auth/session", submit_307)
    app.router.add_post("/auth/session/final", submit_final)
    app.router.add_post("/oauth/token", token)
    server = TestServer(app, host="localhost")
    await server.start_server()
    try:
        url = str(server.make_url("")).rstrip("/")
        async with PasswordAuth(EMAIL, PASSWORD, base_url=url, cookie_jar=_jar()) as auth:
            assert await auth.access_token() == "tok-307"
            assert auth.token is not None
            assert auth.token.expires_at is None  # boolean expires_in ignored
            assert len(posted) == 1
            assert posted[0]["email"] == EMAIL
    finally:
        await server.close()


async def test_exchange_helpers_and_null_refresh_preservation():
    seen: list[dict[str, str]] = []
    app = web.Application()

    async def token(req: web.Request) -> web.Response:
        form = dict(await req.post())
        seen.append(form)
        if form["grant_type"] == "authorization_code":
            return web.json_response(
                {
                    "access_token": "tok-1",
                    "refresh_token": "ref-1",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
            )
        # Simulate server returning null refresh_token on refresh: must keep old one.
        return web.json_response(
            {
                "access_token": "tok-2",
                "refresh_token": None,
                "expires_in": 3600,
            }
        )

    app.router.add_post("/oauth/token", token)
    server = TestServer(app, host="localhost")
    await server.start_server()
    try:
        base = str(server.make_url("")).rstrip("/")
        async with aiohttp.ClientSession() as session:
            tok1 = await exchange_authorization_code(
                session,
                "the-code",
                "the-verifier",
                device_fingerprint="fp-1",
                device_name="HA",
                base_url=base,
            )
            assert tok1.access_token == "tok-1"
            assert tok1.refresh_token == "ref-1"
            assert seen[-1]["skylight_api_client_device_fingerprint"] == "fp-1"
            assert seen[-1]["skylight_api_client_device_name"] == "HA"
            assert seen[-1]["source"] == "js-mobile"

            tok2 = await exchange_refresh_token(
                session,
                "ref-1",
                device_fingerprint="fp-1",
                device_name="HA",
                base_url=base,
            )
            assert tok2.access_token == "tok-2"
            assert tok2.refresh_token == "ref-1"
            assert seen[-1]["skylight_api_client_device_fingerprint"] == "fp-1"
            assert seen[-1]["source"] == "web"
    finally:
        await server.close()


async def test_refresh_token_auth_lifecycle_and_dedupe():
    import asyncio

    seen: list[dict[str, str]] = []
    revoked: list[dict[str, str]] = []
    issued = 0
    app = web.Application()

    async def token(req: web.Request) -> web.Response:
        nonlocal issued
        form = dict(await req.post())
        seen.append(form)
        if form.get("refresh_token") == "bad":
            return web.json_response({"error": "invalid_grant"}, status=400)
        issued += 1
        return web.json_response(
            {
                "access_token": f"access-{issued}",
                "refresh_token": f"refresh-{issued}",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        )

    async def revoke(req: web.Request) -> web.Response:
        revoked.append(dict(await req.post()))
        return web.Response(status=200)

    app.router.add_post("/oauth/token", token)
    app.router.add_post("/oauth/revoke", revoke)
    server = TestServer(app, host="localhost")
    await server.start_server()
    try:
        base = str(server.make_url("")).rstrip("/")

        # Validation errors on construction
        with pytest.raises(ValueError, match="not both"):
            RefreshTokenAuth(Token(access_token="a"), access_token="b")
        with pytest.raises(ValueError, match="non-empty"):
            RefreshTokenAuth()
        with pytest.raises(ValueError, match="non-empty"):
            RefreshTokenAuth(Token(access_token=""))
        with pytest.raises(ValueError, match="non-empty"):
            RefreshTokenAuth(access_token="   ", refresh_token="  ")
        with pytest.raises(ValueError, match="non-empty"):
            RefreshTokenAuth(Token(access_token="   ", refresh_token="  "))

        # Whitespace access_token with valid refresh_token refreshes immediately
        async with RefreshTokenAuth(
            access_token="   ", refresh_token="ref-ws", base_url=base
        ) as auth_ws:
            assert await auth_ws.access_token() == "access-1"
            assert issued == 1

        # on_token failure keeps rotated token in memory and retries persistence on next read
        fail_once = True
        persisted: list[Token] = []

        def flaky_on_token(tok: Token) -> None:
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise OSError("disk full")
            persisted.append(tok)

        async with RefreshTokenAuth(
            access_token="stale",
            refresh_token="ref-flaky",
            on_token=flaky_on_token,
            base_url=base,
        ) as auth_flaky:
            with pytest.raises(OSError, match="disk full"):
                await auth_flaky.refresh()
            # Next call retries on_token without re-refreshing the already-rotated token
            assert await auth_flaky.refresh_if_stale("stale") == "access-2"
            assert len(persisted) == 1 and persisted[0].access_token == "access-2"
            assert issued == 2

        # Proactive refresh + on_token callback + concurrent refresh_if_stale dedupe
        stored: list[Token] = []
        expiring = Token(
            access_token="old",
            refresh_token="ref-0",
            expires_at=datetime.now(UTC) + timedelta(seconds=10),
        )
        async with RefreshTokenAuth(
            expiring,
            device_fingerprint="fp-9",
            device_name="HA",
            on_token=stored.append,
            base_url=base,
        ) as auth:
            assert await auth.access_token() == "access-3"
            assert auth.token is not None and auth.token.refresh_token == "refresh-3"
            assert len(stored) == 1
            assert seen[-1]["skylight_api_client_device_fingerprint"] == "fp-9"
            assert seen[-1]["skylight_api_client_device_name"] == "HA"

            # Subsequent call reuses valid token
            assert await auth.access_token() == "access-3"
            assert issued == 3

            # Concurrent refresh_if_stale refreshes only once
            results = await asyncio.gather(*(auth.refresh_if_stale("access-3") for _ in range(4)))
            assert results == ["access-4"] * 4
            assert issued == 4

            # Direct refresh forces rotation
            assert await auth.refresh() == "access-5"
            assert issued == 5

            # Revoke clears token and blocks further use
            await auth.revoke()
            assert auth.token is None
            assert len(revoked) == 1 and revoked[0]["token"] == "access-5"
            await auth.revoke()  # second revoke is a no-op
            with pytest.raises(AuthenticationError, match="revoked"):
                await auth.access_token()
            with pytest.raises(AuthenticationError, match="revoked"):
                await auth.refresh()
            with pytest.raises(AuthenticationError, match="revoked"):
                await auth.refresh_if_stale("access-5")

        # Refresh-token-only revoke sends refresh_token to /oauth/revoke
        async with RefreshTokenAuth(refresh_token="ref-only-revoke", base_url=base) as auth_rev:
            await auth_rev.revoke()
            assert revoked[-1]["token"] == "ref-only-revoke"
            assert auth_rev.token is None

        # Refresh-token-only construction (no access_token yet)
        async with RefreshTokenAuth(refresh_token="ref-start", base_url=base) as auth2:
            assert await auth2.access_token() == "access-6"

        # Rejected refresh raises AuthenticationError (never password login)
        async with RefreshTokenAuth(
            access_token="stale", refresh_token="bad", base_url=base
        ) as auth3:
            with pytest.raises(AuthenticationError, match="invalid_grant"):
                await auth3.refresh()

        # Missing refresh token raises AuthenticationError on refresh
        async with RefreshTokenAuth(access_token="only", base_url=base) as auth4:
            assert await auth4.access_token() == "only"
            with pytest.raises(AuthenticationError, match="no refresh token"):
                await auth4.refresh()

        # Supplied closed session raises AuthenticationError and does not wipe token on revoke
        closed_session = aiohttp.ClientSession()
        await closed_session.close()
        auth5 = RefreshTokenAuth(refresh_token="ref-0", session=closed_session, base_url=base)
        with pytest.raises(AuthenticationError, match="session is closed"):
            await auth5.access_token()
        with pytest.raises(AuthenticationError, match="session is closed"):
            await auth5.revoke()
        assert auth5.token is not None
        await auth5.close()
    finally:
        await server.close()
