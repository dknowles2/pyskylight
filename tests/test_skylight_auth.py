"""Tests for signing in to Skylight, against a fake of its sign-in pages.

The fake follows the flow verified live on 2026-11-11: the Rails sign-in form,
the password POST, the emailed-code challenge when Skylight wants one, then the
OAuth authorize and token steps. It counts the emails it would have sent, which
is the one thing a background sign-in must never do.
"""

import asyncio
import base64
import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pyskylight.auth import LoginChallenge, SkylightAuth
from pyskylight.const import REDIRECT_URI
from pyskylight.exceptions import (
    ApiError,
    AuthenticationError,
    ChallengeExpiredError,
    InvalidVerificationCodeError,
    RateLimitError,
    TermsAcceptanceRequiredError,
    VerificationRequiredError,
)
from pyskylight.models import Token

EMAIL = "user@example.com"
PASSWORD = "hunter2"
CODE = "123456"
FINGERPRINT = "device-1"


@dataclass
class FakeSkylight:
    """What the fake server has seen and decided."""

    wants_code: bool = False
    success_query: str = ""
    password_status: int | None = None
    wants_terms: bool = False
    form_status: int | None = None
    form_redirect: str | None = None
    meta_token_only: bool = False
    rerender_on_wrong_password: bool = False
    after_password: str | None = None
    start_loops: bool = False
    after_code: str | None = None
    submit_status: int | None = None
    authorize_status: int | None = None
    token_status: int | None = None
    authorize_error: str | None = None
    authorize_state: str | None = None
    authorize_detours: int = 0
    detours_taken: int = 0
    issued_state: str = ""
    issued_challenge: str = ""
    emails_sent: int = 0
    wrong_codes: int = 0
    drops_after_wrong_code: bool = False
    form_round: int = 0
    signed_in: set[str] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)
    challenges: dict[str, str] = field(default_factory=dict)
    refresh_tokens: set[str] = field(default_factory=lambda: {"refresh-0"})
    token_requests: list[dict[str, str]] = field(default_factory=list)
    issued: int = 0

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/auth/session/new", self.sign_in_form)
        app.router.add_post("/auth/session", self.sign_in)
        app.router.add_get("/auth/mfa_challenge/start", self.challenge_start)
        app.router.add_get("/auth/mfa_challenge/new", self.challenge_form)
        app.router.add_post("/auth/mfa_challenge", self.challenge_submit)
        app.router.add_get("/auth/session/success", self.success)
        app.router.add_get("/oauth/authorize", self.authorize)
        app.router.add_get("/oauth/detour", self.detour)
        app.router.add_post("/oauth/token", self.token)
        return app

    @staticmethod
    def _sid(request: web.Request) -> str:
        return request.cookies.get("sid", "")

    @staticmethod
    def _redirect(path: str, sid: str | None = None) -> web.Response:
        response = web.Response(status=302, headers={"Location": path})
        if sid:
            response.set_cookie("sid", sid)
        return response

    @staticmethod
    def _sign_in_page(*, meta_only: bool = False, status: int = 200) -> web.Response:
        # Both tokens, as the real page serves them; only the form's is accepted.
        meta = "form-token" if meta_only else "meta-token"
        hidden = (
            ""
            if meta_only
            else ('<input type="hidden" name="authenticity_token" value="form-token">')
        )
        return web.Response(
            status=status,
            content_type="text/html",
            text=(
                f'<meta name="csrf-token" content="{meta}"><form>{hidden}'
                '<input name="email"><input name="password" type="password"></form>'
            ),
        )

    async def sign_in_form(self, request):
        if self.form_status:
            return web.Response(status=self.form_status, text="Service Unavailable")
        if self.form_redirect is not None:
            return self._redirect(self.form_redirect)
        response = self._sign_in_page(meta_only=self.meta_token_only)
        response.set_cookie("sid", secrets.token_hex(8))
        return response

    async def sign_in(self, request):
        if self.password_status:
            return web.Response(status=self.password_status, text="Service Unavailable")
        form = await request.post()
        sid = self._sid(request)
        if form.get("authenticity_token") != "form-token" or not sid:
            return web.Response(status=422, text="InvalidAuthenticityToken")
        if form.get("email") != EMAIL or form.get("password") != PASSWORD:
            if self.rerender_on_wrong_password:
                return self._sign_in_page(status=422)
            return self._redirect("/auth/session/new")
        return self._redirect(self._after_password(sid))

    def _after_password(self, sid: str) -> str:
        """Where a right password leads."""
        if self.after_password:
            return self.after_password
        if self.wants_terms:
            return "/auth/terms_acceptance/new"
        if self.wants_code:
            self.pending.add(sid)
            return "/auth/mfa_challenge/start"
        self.signed_in.add(sid)
        return "/auth/session/success"

    async def challenge_start(self, request):
        if self._sid(request) not in self.pending:
            return self._redirect("/auth/session/new")
        if self.start_loops:
            return self._redirect("/auth/mfa_challenge/start")
        self.emails_sent += 1
        return self._redirect("/auth/mfa_challenge/new")

    async def challenge_form(self, request):
        sid = self._sid(request)
        if sid not in self.pending:
            return self._redirect("/auth/session/new")
        self.form_round += 1
        self.challenges[sid] = f"mfa-token-{self.form_round}"
        return web.Response(
            content_type="text/html",
            text=(
                '<input name="utf8" type="hidden" value="&#x2713;">'
                f'<input value="{self.challenges[sid]}" name="authenticity_token" type="hidden">'
                '<input name="code">'
            ),
        )

    async def challenge_submit(self, request):
        if self.submit_status:
            return web.Response(status=self.submit_status, text="no redirect")
        form = await request.post()
        sid = self._sid(request)
        if sid not in self.pending or form.get("authenticity_token") != self.challenges.get(sid):
            return self._redirect("/auth/session/new")
        if form.get("code") != CODE:
            self.wrong_codes += 1
            if self.drops_after_wrong_code:
                # Sends the browser back to the form, which then isn't there.
                self.pending.discard(sid)
            if self.wrong_codes >= 3:
                self.pending.discard(sid)
                return self._redirect("/auth/session/new")
            return self._redirect("/auth/mfa_challenge/new")
        self.pending.discard(sid)
        if self.after_code:
            return self._redirect(self.after_code)
        self.signed_in.add(sid)
        return self._redirect(f"/auth/session/success{self.success_query}")

    async def success(self, request):
        return web.Response(text="signed in")

    async def authorize(self, request):
        if self._sid(request) not in self.signed_in:
            return self._redirect("/auth/session/new")
        if self.authorize_status:
            return web.Response(status=self.authorize_status, text="no code for you")
        query = request.query
        if query.get("code_challenge_method") != "S256" or not query.get("code_challenge"):
            return web.Response(status=400, text="Code challenge is required.")
        self.issued_challenge = query["code_challenge"]
        self.issued_state = self.authorize_state or query["state"]
        if self.authorize_detours:
            return self._redirect("/oauth/detour")
        return self._redirect(self._callback())

    async def detour(self, request):
        """An extra same-origin hop on the way to the app's redirect URI."""
        self.detours_taken += 1
        if self.detours_taken < self.authorize_detours:
            return self._redirect("/oauth/detour")
        return self._redirect(self._callback())

    def _callback(self) -> str:
        if self.authorize_error:
            params = {"error": self.authorize_error}
        else:
            params = {"code": "auth-code", "state": self.issued_state}
        return f"{REDIRECT_URI}?{urlencode(params)}"

    async def token(self, request):
        if self.token_status:
            return web.Response(status=self.token_status, text="Service Unavailable")
        form = dict(await request.post())
        self.token_requests.append(form)
        if form["grant_type"] == "authorization_code":
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if form["code"] != "auth-code" or challenge != self.issued_challenge:
                return web.json_response({"error": "invalid_grant"}, status=400)
        elif form["refresh_token"] not in self.refresh_tokens:
            return web.json_response({"error": "invalid_grant"}, status=400)
        else:
            # Skylight rotates refresh tokens: the old one stops working.
            self.refresh_tokens.discard(form["refresh_token"])
        self.issued += 1
        refresh = f"refresh-{self.issued}"
        self.refresh_tokens.add(refresh)
        return web.json_response(
            {"access_token": f"access-{self.issued}", "refresh_token": refresh, "expires_in": 7200}
        )


@pytest.fixture
def skylight():
    """The fake's state."""
    return FakeSkylight()


@pytest.fixture
async def base_url(skylight):
    server = TestServer(skylight.app(), host="localhost")
    await server.start_server()
    try:
        yield str(server.make_url("")).rstrip("/")
    finally:
        await server.close()


@pytest.fixture
async def session():
    """The caller's session, which refresh grants go through."""
    async with aiohttp.ClientSession() as client_session:
        yield client_session


def make_auth(base_url, session, *, password=PASSWORD, token=None, stored=None, **kwargs):
    # A bare `localhost` needs an unsafe jar; see `_jar` in test_auth.py.
    return SkylightAuth(
        EMAIL,
        password,
        device_fingerprint=FINGERPRINT,
        token=token,
        on_token=stored.append if stored is not None else None,
        session=session,
        base_url=base_url,
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        **kwargs,
    )


async def test_signing_in_without_a_code(skylight, base_url, session):
    """With no challenge, the interactive sign-in returns a token straight away."""
    stored: list[Token] = []
    auth = make_auth(base_url, session, stored=stored)

    token = await auth.start_login()

    assert isinstance(token, Token)
    assert token.access_token == "access-1"
    assert stored == [token]
    assert skylight.emails_sent == 0
    exchange = skylight.token_requests[-1]
    assert exchange["skylight_api_client_device_fingerprint"] == FINGERPRINT
    assert exchange["redirect_uri"] == REDIRECT_URI


async def test_a_background_sign_in_never_sends_a_code(skylight, base_url, session):
    """A poll that needs a sign-in stops before Skylight mails anything."""
    skylight.wants_code = True
    auth = make_auth(base_url, session)

    with pytest.raises(VerificationRequiredError):
        await auth.access_token()

    assert skylight.emails_sent == 0
    # A reauth is what the coordinator makes of it.
    assert issubclass(VerificationRequiredError, AuthenticationError)


async def test_signing_in_with_the_emailed_code(skylight, base_url, session):
    """The challenge holds the session open; a wrong code can be retried."""
    skylight.wants_code = True
    stored: list[Token] = []
    auth = make_auth(base_url, session, stored=stored)

    challenge = await auth.start_login()
    assert isinstance(challenge, LoginChallenge)
    assert skylight.emails_sent == 1
    assert stored == []

    with pytest.raises(InvalidVerificationCodeError):
        await challenge.submit("000000")
    # The retry posts the form's fresh CSRF token, not the stale one.
    token = await challenge.submit(" 123 456 ")

    assert token.access_token == "access-1"
    assert auth.token == token
    assert stored == [token]
    assert skylight.emails_sent == 1
    assert await auth.access_token() == "access-1"


async def test_a_malformed_code_is_refused_without_asking_skylight(skylight, base_url, session):
    """Six digits or nothing; a typo costs no attempt."""
    skylight.wants_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)

    with pytest.raises(InvalidVerificationCodeError):
        await challenge.submit("12ab56")
    assert skylight.wrong_codes == 0
    await challenge.close()


async def test_a_new_code_can_be_requested(skylight, base_url, session):
    """Resending mails again and keeps the challenge usable."""
    skylight.wants_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)

    await challenge.resend()
    assert skylight.emails_sent == 2
    assert (await challenge.submit(CODE)).access_token == "access-1"


async def test_too_many_wrong_codes_end_the_sign_in(skylight, base_url, session):
    """Skylight dropping the challenge is reported as expired, not as a bad code."""
    skylight.wants_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)

    for _ in range(2):
        with pytest.raises(InvalidVerificationCodeError):
            await challenge.submit("000000")
    with pytest.raises(ChallengeExpiredError):
        await challenge.submit("000000")


async def test_a_wrong_password_is_not_mistaken_for_a_code_request(skylight, base_url, session):
    """A refused password says so, and mails nothing."""
    skylight.wants_code = True
    auth = make_auth(base_url, session, password="wrong")

    with pytest.raises(AuthenticationError) as err:
        await auth.start_login()

    assert not isinstance(err.value, VerificationRequiredError)
    assert skylight.emails_sent == 0


async def test_a_stored_token_needs_no_sign_in(skylight, base_url, session):
    """After a restart the stored token is used as is."""
    skylight.wants_code = True
    stored: list[Token] = []
    token = Token(
        access_token="stored",
        refresh_token="refresh-0",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    auth = make_auth(base_url, session, token=token, stored=stored)

    assert await auth.access_token() == "stored"
    assert stored == []
    assert skylight.token_requests == []


async def test_an_expired_token_is_refreshed_and_stored(skylight, base_url, session):
    """The rotated refresh token is handed over, so the next restart can use it."""
    skylight.wants_code = True
    stored: list[Token] = []
    token = Token(
        access_token="stored",
        refresh_token="refresh-0",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    auth = make_auth(base_url, session, token=token, stored=stored)

    assert await auth.access_token() == "access-1"
    assert [t.refresh_token for t in stored] == ["refresh-1"]
    assert skylight.emails_sent == 0

    # A 401 forces another refresh, with the rotated token.
    assert await auth.refresh() == "access-2"
    assert [t.refresh_token for t in stored] == ["refresh-1", "refresh-2"]


async def test_a_refused_refresh_token_asks_for_reauth(skylight, base_url, session):
    """A revoked refresh token falls back to a sign-in, which needs the code."""
    skylight.wants_code = True
    token = Token(
        access_token="stored",
        refresh_token="revoked",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    auth = make_auth(base_url, session, token=token)

    with pytest.raises(VerificationRequiredError):
        await auth.access_token()
    assert skylight.emails_sent == 0


async def test_a_query_on_the_success_redirect_is_fine(skylight, base_url, session):
    """Steps are matched on the path, so a query string does not derail them."""
    skylight.wants_code = True
    skylight.success_query = "?from=mfa"
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)

    assert (await challenge.submit(CODE)).access_token == "access-1"


async def test_an_outage_is_not_reported_as_a_wrong_password(skylight, base_url, session):
    """A 5xx on the password step is a connection problem, which the flow retries."""
    skylight.password_status = 503
    with pytest.raises(ApiError) as err:
        await make_auth(base_url, session).start_login()
    assert not isinstance(err.value, AuthenticationError)


async def test_updated_terms_are_not_mistaken_for_a_wrong_password(skylight, base_url, session):
    """Skylight's terms page blocks every sign-in until accepted in a browser."""
    skylight.wants_terms = True
    for interactive in (True, False):
        auth = make_auth(base_url, session)
        with pytest.raises(TermsAcceptanceRequiredError):
            if interactive:
                await auth.start_login()
            else:
                await auth.access_token()
    assert skylight.emails_sent == 0


async def test_a_background_sign_in_without_a_code_is_kept(skylight, base_url, session):
    """When Skylight asks for no code, a poll can still sign in on its own."""
    stored: list[Token] = []
    auth = make_auth(base_url, session, stored=stored)

    assert await auth.access_token() == "access-1"
    assert [t.access_token for t in stored] == ["access-1"]


async def test_the_meta_tag_token_is_the_fallback(skylight, base_url, session):
    """A sign-in page with no hidden token input still yields the CSRF token."""
    skylight.meta_token_only = True
    assert isinstance(await make_auth(base_url, session).start_login(), Token)


async def test_an_extra_hop_before_the_authorization_code_is_followed(skylight, base_url, session):
    """Same-origin redirects on the way to the code are followed."""
    skylight.authorize_detours = 1
    assert isinstance(await make_auth(base_url, session).start_login(), Token)


async def test_a_re_rendered_sign_in_form_is_a_wrong_password(skylight, base_url, session):
    """Rails may render the form again (HTTP 422) rather than redirect."""
    skylight.rerender_on_wrong_password = True
    with pytest.raises(AuthenticationError, match="rejected the email or password"):
        await make_auth(base_url, session, password="wrong").start_login()


@pytest.mark.parametrize(
    ("knobs", "error", "message"),
    [
        ({"form_status": 503}, ApiError, "returned HTTP 503"),
        (
            {"form_redirect": "/maintenance?next=1"},
            AuthenticationError,
            r"redirected to /maintenance$",
        ),
        ({"form_redirect": ""}, AuthenticationError, "no Location header"),
        ({"after_password": "/auth/new_thing"}, AuthenticationError, "unexpected step"),
        ({"after_password": "https://elsewhere.example/"}, AuthenticationError, "off Skylight"),
        ({"wants_code": True, "start_loops": True}, AuthenticationError, "too many redirects"),
        ({"authorize_status": 500}, ApiError, "returned HTTP 500"),
        ({"authorize_status": 200}, AuthenticationError, "answered HTTP 200"),
        ({"authorize_error": "access_denied"}, AuthenticationError, "denied: access_denied"),
        ({"authorize_state": "forged"}, AuthenticationError, "state mismatch"),
        ({"authorize_detours": 10}, AuthenticationError, "did not return an authorization"),
    ],
)
async def test_a_failed_sign_in_says_where(skylight, base_url, session, knobs, error, message):
    """Each way a sign-in can stop gets a reason, and never follows Skylight elsewhere."""
    for knob, value in knobs.items():
        setattr(skylight, knob, value)
    with pytest.raises(error, match=message):
        await make_auth(base_url, session).start_login()
    assert skylight.emails_sent == 0


async def test_updated_terms_after_the_code_end_the_sign_in(skylight, base_url, session):
    """The terms page can also come after the code; the session is let go."""
    skylight.wants_code = True
    skylight.after_code = "/auth/terms_acceptance/new"
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)

    with pytest.raises(TermsAcceptanceRequiredError):
        await challenge.submit(CODE)
    # Closing again is harmless.
    await challenge.close()


@pytest.mark.parametrize(
    ("status", "error"),
    [(503, ApiError), (200, AuthenticationError)],
)
async def test_a_code_step_with_no_redirect_is_reported(skylight, base_url, session, status, error):
    """An outage is a connection problem; anything else unexpected is not a wrong code."""
    skylight.wants_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)
    skylight.submit_status = status

    with pytest.raises(error) as err:
        await challenge.submit(CODE)
    assert not isinstance(err.value, InvalidVerificationCodeError)
    await challenge.close()


async def test_asking_for_a_new_code_after_skylight_gave_up(skylight, base_url, session):
    """A resend on a sign-in Skylight already dropped reports it as expired."""
    skylight.wants_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)
    skylight.pending.clear()

    with pytest.raises(ChallengeExpiredError):
        await challenge.resend()
    assert challenge._session.closed


async def test_a_sign_in_dropped_after_a_wrong_code_is_let_go(skylight, base_url, session):
    """Finding the code form gone closes the session: nobody can retry on it."""
    skylight.wants_code = True
    skylight.drops_after_wrong_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)

    with pytest.raises(ChallengeExpiredError):
        await challenge.submit("000000")
    assert challenge._session.closed


@pytest.mark.parametrize("method", ["access_token", "refresh"])
async def test_each_new_token_is_reported_once(skylight, base_url, session, method):
    """Callers waiting out someone else's refresh don't report its token again."""
    stored = []
    token = Token(
        access_token="stored",
        refresh_token="refresh-0",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    auth = make_auth(base_url, session, token=token, stored=stored)

    await asyncio.gather(*(getattr(auth, method)() for _ in range(3)))

    issued = [f"access-{n + 1}" for n in range(skylight.issued)]
    assert [t.access_token for t in stored] == issued
    assert len(issued) == (1 if method == "access_token" else 3)


async def test_the_device_is_named(skylight, base_url, session):
    """The exchange carries what the caller wants the device called."""
    await make_auth(base_url, session, device_name="Kitchen").start_login()
    exchange = skylight.token_requests[-1]
    assert exchange["skylight_api_client_device_name"] == "Kitchen"
    assert exchange["skylight_api_client_device_hardware"] == "Kitchen"


@pytest.mark.parametrize(("status", "error"), [(503, ApiError), (429, RateLimitError)])
async def test_a_token_endpoint_outage_does_not_trigger_reauth(
    skylight, base_url, session, status, error
):
    """A 5xx or 429 on /oauth/token surfaces as an API error rather than falling back to login."""
    skylight.wants_code = True
    skylight.token_status = status
    token = Token(
        access_token="stored",
        refresh_token="refresh-0",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    auth = make_auth(base_url, session, token=token)

    with pytest.raises(error) as err:
        await auth.access_token()
    assert not isinstance(err.value, AuthenticationError)
    assert skylight.emails_sent == 0

    skylight.token_status = None
    assert await auth.access_token() == "access-1"


async def test_a_failed_authorize_after_code_still_closes_the_challenge(
    skylight, base_url, session
):
    """Once the code is accepted, an authorize failure still closes the session."""
    skylight.wants_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)
    skylight.authorize_status = 500

    with pytest.raises(ApiError):
        await challenge.submit(CODE)
    assert challenge._session.closed


async def test_a_closed_challenge_cannot_be_reused(skylight, base_url, session):
    """Calling submit or resend on a closed challenge raises ChallengeExpiredError."""
    skylight.wants_code = True
    challenge = await make_auth(base_url, session).start_login()
    assert isinstance(challenge, LoginChallenge)
    await challenge.close()

    with pytest.raises(ChallengeExpiredError):
        await challenge.submit(CODE)
    with pytest.raises(ChallengeExpiredError):
        await challenge.resend()


async def test_context_manager_preserves_skylight_auth_type(skylight, base_url, session):
    """Using SkylightAuth as an async context manager keeps its subclass methods."""
    async with make_auth(base_url, session) as auth:
        result = await auth.start_login()
    assert isinstance(result, Token)


async def test_refresh_sends_device_fingerprint_and_metadata(skylight, base_url, session):
    """SkylightAuth refresh requests carry the device fingerprint and web metadata."""
    token = Token(
        access_token="stored",
        refresh_token="refresh-0",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    auth = make_auth(base_url, session, token=token, device_name="Kitchen")

    assert await auth.access_token() == "access-1"
    refresh_req = skylight.token_requests[-1]
    assert refresh_req["grant_type"] == "refresh_token"
    assert refresh_req["scope"] == "everything"
    assert refresh_req["skylight_api_client_device_fingerprint"] == FINGERPRINT
    assert refresh_req["skylight_api_client_device_name"] == "Kitchen"
    assert refresh_req["skylight_api_client_device_os_version"] == "10"
    assert refresh_req["source"] == "web"


async def test_concurrent_refresh_if_stale_refreshes_once(skylight, base_url, session):
    """Concurrent 401 retries sharing the same stale token only refresh once."""
    stored: list[Token] = []
    token = Token(
        access_token="stale-access",
        refresh_token="refresh-0",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    auth = make_auth(base_url, session, token=token, stored=stored)

    results = await asyncio.gather(*(auth.refresh_if_stale("stale-access") for _ in range(4)))
    assert results == ["access-1", "access-1", "access-1", "access-1"]
    assert skylight.issued == 1
    assert len(stored) == 1


@pytest.mark.parametrize(
    ("location", "message"),
    [
        ("/auth/session/new\t?x=1", "control characters"),
        ("https://[::1", "unparseable URL"),
        ("////evil.example/foo", "off Skylight"),
    ],
)
async def test_skylight_auth_rejects_bad_redirect_locations(
    skylight, base_url, session, location, message
):
    """SkylightAuth._path rejects control characters, bad URLs, and scheme-relative paths."""
    skylight.form_redirect = location
    with pytest.raises(AuthenticationError, match=message):
        await make_auth(base_url, session).start_login()
