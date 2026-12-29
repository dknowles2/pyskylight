"""Authentication for the Skylight API.

Skylight uses the OAuth 2.0 authorization code flow with PKCE. The email and
password go into a login form on a web page:

1. ``GET /oauth/authorize`` redirects to ``/auth/session/new`` and sets a
   ``skylightcloud_session`` cookie. The login page contains a CSRF token in
   ``<meta name="csrf-token">``.
2. ``POST /auth/session`` sends ``authenticity_token``, ``email``, and
   ``password``. It redirects back to ``/oauth/authorize``.
3. ``/oauth/authorize`` then redirects to the ``redirect_uri`` of the app, with
   ``?code=...&state=...``.
4. ``POST /oauth/token`` sends the code and the PKCE ``code_verifier``. It
   returns an access token and a refresh token.

:class:`PasswordAuth` does all of these steps without a browser. If you already
have a token, use :class:`TokenAuth`, which does not log in.

Since November 2026 Skylight may answer a correct password with a six-digit code
mailed to the account, or with its updated terms, neither of which a headless
flow can get past. :class:`SkylightAuth` handles both:

* It starts from a stored token and reports every new one through ``on_token``,
  so a restart needs no sign-in at all.
* When a sign-in is unavoidable and nobody is there to finish it (no token, or
  the refresh token was refused), it stops *before* ``/auth/mfa_challenge/start``,
  the request that sends the mail. A background refresh must never mail a code
  nobody is waiting for.
* :meth:`SkylightAuth.start_login` is the interactive sign-in. When Skylight asks
  for a code it returns a :class:`LoginChallenge`, which holds the half-signed-in
  session open until the code is typed in.

Its steps follow the flow verified live on 2026-11-11 (chrischall/skylight-mcp
#276 and #277): the sign-in form first, then the password, the code if asked,
and only then ``/oauth/authorize``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import re
import secrets
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import Any, TypeVar
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp

from .const import (
    BASE_URL,
    CLIENT_ID,
    DEFAULT_TIMEOUT,
    LOGIN_USER_AGENT,
    REDIRECT_URI,
    SCOPE,
    TOKEN_EXPIRY_MARGIN,
    USER_AGENT,
)
from .exceptions import (
    ApiError,
    AuthenticationError,
    ChallengeExpiredError,
    InvalidVerificationCodeError,
    RateLimitError,
    TermsAcceptanceRequiredError,
    VerificationRequiredError,
)
from .models import Token

__all__ = ["Auth", "TokenAuth", "PasswordAuth", "SkylightAuth", "LoginChallenge"]

_CSRF_RE = re.compile(
    r"""<meta[^>]+name=["']csrf-token["'][^>]+content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)

# Where the sign-in can land, matched on the path alone.
_SIGNED_IN = "/auth/session/success"
_SIGN_IN_FORM = "/auth/session/new"
_CHALLENGE = "/auth/mfa_challenge"
_TERMS = "/auth/terms_acceptance"
_TERMS_MESSAGE = (
    "Skylight wants updated terms accepted; sign in at app.ourskylight.com,"
    " accept them, then sign in again"
)

_INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
_TOKEN_NAME_RE = re.compile(r"""\bname\s*=\s*["']authenticity_token["']""", re.IGNORECASE)
_VALUE_RE = re.compile(r"""\bvalue\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
_PASSWORD_FIELD_RE = re.compile(r"""\bname\s*=\s*["']password["']""", re.IGNORECASE)
_CODE_RE = re.compile(r"[0-9]{6}")

_PasswordAuthT = TypeVar("_PasswordAuthT", bound="PasswordAuth")


def _pkce_pair() -> tuple[str, str]:
    """Return a ``(code_verifier, code_challenge)`` pair for PKCE with SHA-256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _csrf_token(page: str) -> str:
    match = _CSRF_RE.search(page)
    if not match:
        raise AuthenticationError("could not find a CSRF token on the login page")
    return html.unescape(match.group(1))


def _form_token(page: str) -> str:
    """Return the CSRF token a Rails form posts.

    The form's hidden ``authenticity_token`` input is preferred: Skylight's pages
    carry both it and a ``csrf-token`` meta tag, with different values, and the
    POST was verified against the input. The meta tag is the fallback.
    """
    for tag in _INPUT_RE.findall(page):
        if _TOKEN_NAME_RE.search(tag) and (value := _VALUE_RE.search(tag)):
            return html.unescape(value.group(1))
    return _csrf_token(page)


def _bare(path: str | None) -> str | None:
    """Return a redirect path without its query, for comparing and for messages."""
    return path.split("?", 1)[0] if path is not None else None


class Auth(ABC):
    """Supplies the bearer token for API requests, and gets a new one if necessary."""

    @abstractmethod
    async def access_token(self) -> str:
        """Return a valid access token. Log in if necessary."""

    async def refresh(self) -> str:
        """Get a new access token and return it.

        The client calls this method after a ``401`` or ``403``. The default
        implementation returns the current token.
        """
        return await self.access_token()

    async def close(self) -> None:
        """Close all resources that this object created."""
        return None


class TokenAuth(Auth):
    """Uses a token that you already have, for example from the traffic of the app.

    Args:
        access_token: The bearer token to send.
    """

    def __init__(self, access_token: str) -> None:
        self._access_token = access_token

    async def access_token(self) -> str:
        """Return the token that was passed to the constructor."""
        return self._access_token

    async def refresh(self) -> str:
        """Raise an error, because this class cannot get a new token."""
        raise AuthenticationError(
            "the supplied access token was rejected and TokenAuth cannot refresh it"
        )


class PasswordAuth(Auth):
    """Logs in with an email and password, and gets a new token when necessary.

    Args:
        email: Skylight account email.
        password: Skylight account password.
        session: Optional session for the calls that refresh or revoke a token.
            The login always uses its own private session. Thus, the login cookie
            does not go into the cookie jar of your application.
        base_url: Use a different host for authentication. This is useful for
            tests.
        cookie_jar: Cookie jar for the private login session. The default jar
            works with the real host. aiohttp does not store cookies for some
            hosts, such as an IP address, or ``localhost`` on aiohttp < 3.10. For
            these hosts, supply a different jar.
        timeout: Time limit for each authentication request, in seconds.
    """

    def __init__(
        self,
        email: str,
        password: str,
        *,
        session: aiohttp.ClientSession | None = None,
        base_url: str = BASE_URL,
        cookie_jar: aiohttp.abc.AbstractCookieJar | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._email = email
        self._password = password
        self._base_url = base_url.rstrip("/")
        self._cookie_jar = cookie_jar
        self._session = session
        self._owns_session = session is None
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._token: Token | None = None
        self._lock = asyncio.Lock()

    @property
    def token(self) -> Token | None:
        """The current token, or ``None`` before the first login."""
        return self._token

    async def __aenter__(self: _PasswordAuthT) -> _PasswordAuthT:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the session, if this object created it."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        if self._owns_session:
            self._session = None

    async def access_token(self) -> str:
        """Return a valid access token. Log in or refresh the token if necessary."""
        async with self._lock:
            token = self._token
            if token is None:
                token = self._accept(await self._login())
            elif self._needs_refresh(token):
                token = self._accept(await self._refresh_or_login(token))
            return token.access_token

    async def refresh(self) -> str:
        """Get a new access token. Use the refresh token if possible, or log in again."""
        async with self._lock:
            return self._accept(await self._refresh_or_login(self._token)).access_token

    def _accept(self, token: Token) -> Token:
        """Adopt a newly issued token. Call with the lock held."""
        self._token = token
        return token

    async def revoke(self) -> None:
        """Sign out: revoke the current access token and delete it from this object."""
        async with self._lock:
            token = self._token
            self._token = None
            if token is None:
                return
            session = await self._get_session()
            async with session.post(
                f"{self._base_url}/oauth/revoke",
                data={"token": token.access_token, "client_id": CLIENT_ID},
                headers=self._headers(),
                timeout=self._timeout,
            ) as resp:
                await resp.read()

    @staticmethod
    def _needs_refresh(token: Token) -> bool:
        if token.expires_at is None:
            return False
        margin = timedelta(seconds=TOKEN_EXPIRY_MARGIN)
        return datetime.now(token.expires_at.tzinfo) >= token.expires_at - margin

    @staticmethod
    def _headers() -> dict[str, str]:
        return {"User-Agent": USER_AGENT}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            if not self._owns_session:
                raise AuthenticationError("the supplied aiohttp session is closed")
            self._session = aiohttp.ClientSession()
        return self._session

    async def _refresh_or_login(self, token: Token | None) -> Token:
        if token is not None and token.refresh_token:
            try:
                return await self._refresh(token.refresh_token)
            except AuthenticationError:
                pass
        return await self._login()

    async def _refresh(self, refresh_token: str) -> Token:
        session = await self._get_session()
        return await self._exchange(
            session,
            {
                "grant_type": "refresh_token",
                "client_id": CLIENT_ID,
                "refresh_token": refresh_token,
            },
        )

    async def _login(self) -> Token:
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(24)

        # Use a private cookie jar, so that only this login can use the login cookie.
        async with aiohttp.ClientSession(
            headers=self._headers(), cookie_jar=self._cookie_jar
        ) as session:
            authorize_params = {
                "client_id": CLIENT_ID,
                "response_type": "code",
                "scope": SCOPE,
                "redirect_uri": REDIRECT_URI,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
            page, _, code = await self._follow(
                session,
                "GET",
                f"{self._base_url}/oauth/authorize",
                params=authorize_params,
                state=state,
            )
            if code is None:
                if page is None:
                    raise AuthenticationError("authorization request returned no login page")
                page, _, code = await self._follow(
                    session,
                    "POST",
                    f"{self._base_url}/auth/session",
                    data={
                        "authenticity_token": _csrf_token(page),
                        "email": self._email,
                        "password": self._password,
                    },
                    state=state,
                )
            if code is None:
                raise AuthenticationError(
                    "login did not yield an authorization code; check the email and password"
                )

            return await self._exchange(
                session,
                {
                    "grant_type": "authorization_code",
                    "client_id": CLIENT_ID,
                    "code": code,
                    "redirect_uri": REDIRECT_URI,
                    "code_verifier": verifier,
                },
            )

    async def _follow(
        self,
        session: aiohttp.ClientSession,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        state: str | None = None,
        max_redirects: int = 10,
    ) -> tuple[str | None, str | None, str | None]:
        """Follow redirects one at a time, and stop at the OAuth redirect URI.

        Returns ``(body, final_url, code)``. ``code`` is set only if a redirect
        points to :data:`~pyskylight.const.REDIRECT_URI`. This method does not
        request that URL. It reads the authorization code from the ``Location``
        header.
        """
        for _ in range(max_redirects):
            async with session.request(
                method,
                url,
                params=params,
                data=data,
                allow_redirects=False,
                timeout=self._timeout,
            ) as resp:
                if resp.status not in _REDIRECT_STATUSES:
                    return await resp.text(), str(resp.url), None
                location = resp.headers.get("Location", "")
                if not location:
                    raise AuthenticationError(f"HTTP {resp.status} redirect without a Location")
                target = urljoin(str(resp.url), location)

            if target.startswith(REDIRECT_URI):
                query = parse_qs(urlsplit(target).query)
                if error := query.get("error"):
                    raise AuthenticationError(f"authorization denied: {error[0]}")
                code = query.get("code", [None])[0]
                returned_state = query.get("state", [None])[0]
                if code is None:
                    raise AuthenticationError("redirect carried no authorization code")
                if state is not None and returned_state != state:
                    raise AuthenticationError("OAuth state mismatch; aborting login")
                return None, target, code

            url, params, data = target, None, None
            if resp.status in (301, 302, 303):
                method = "GET"

        raise AuthenticationError("too many redirects during login")

    async def _exchange(self, session: aiohttp.ClientSession, data: dict[str, str]) -> Token:
        async with session.post(
            f"{self._base_url}/oauth/token",
            data=data,
            headers=self._headers(),
            timeout=self._timeout,
        ) as resp:
            body: Any = None
            try:
                body = await resp.json(content_type=None)
            except ValueError:
                body = None
            if resp.status != 200 or not isinstance(body, dict):
                detail = ""
                if isinstance(body, dict):
                    detail = str(body.get("error_description") or body.get("error") or "")
                message = f"token endpoint returned HTTP {resp.status}" + (
                    f": {detail}" if detail else ""
                )
                if resp.status == 429:
                    raise RateLimitError(resp.status, message)
                if resp.status >= 500:
                    raise ApiError(resp.status, message)
                raise AuthenticationError(message)

        access_token = body.get("access_token")
        if not access_token:
            raise AuthenticationError("token endpoint returned no access_token")

        expires_at = None
        if isinstance(expires_in := body.get("expires_in"), (int, float)):
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=float(expires_in))

        return Token(
            access_token=access_token,
            refresh_token=body.get("refresh_token"),
            expires_at=expires_at,
            token_type=body.get("token_type") or "Bearer",
        )


class SkylightAuth(PasswordAuth):
    """`PasswordAuth` that starts from a stored token and handles the emailed code.

    Args:
        email: Skylight account email.
        password: Skylight account password.
        device_fingerprint: A stable id for this installation, such as a UUID
            stored alongside the token. Keeping it the same lets Skylight see
            one device rather than a new one per sign-in.
        device_name: What Skylight should call this device.
        token: A previously stored token to start from.
        on_token: Called with each newly issued token, so it can be stored.
            Skylight rotates refresh tokens, so one that is not stored costs a
            fresh sign-in. It runs while the token lock is held, so it must not
            call back into this object.
        session: As for :class:`PasswordAuth`.
        base_url: As for :class:`PasswordAuth`.
        cookie_jar: As for :class:`PasswordAuth`.
        timeout: As for :class:`PasswordAuth`.
    """

    def __init__(
        self,
        email: str,
        password: str,
        *,
        device_fingerprint: str,
        device_name: str = "pyskylight",
        token: Token | None = None,
        on_token: Callable[[Token], None] | None = None,
        session: aiohttp.ClientSession | None = None,
        base_url: str = BASE_URL,
        cookie_jar: aiohttp.abc.AbstractCookieJar | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        super().__init__(
            email,
            password,
            session=session,
            base_url=base_url,
            cookie_jar=cookie_jar,
            timeout=timeout,
        )
        self._token = token
        self._on_token = on_token
        self._device_fingerprint = device_fingerprint
        self._device_name = device_name

    def _accept(self, token: Token) -> Token:
        super()._accept(token)
        if self._on_token is not None:
            self._on_token(token)
        return token

    async def _login(self) -> Token:
        """Sign in without anyone at the keyboard.

        Called by :class:`PasswordAuth` when there is no token or the refresh
        token was refused. If Skylight wants a code this raises
        :class:`VerificationRequiredError` without asking for one to be sent.
        """
        result = await self._sign_in(interactive=False)
        assert isinstance(result, Token)  # interactive=False never returns a challenge
        return result

    async def start_login(self) -> Token | LoginChallenge:
        """Sign in with someone at the keyboard.

        Returns the token, or a :class:`LoginChallenge` when Skylight has emailed
        a code. The challenge owns an open session: call its
        :meth:`~LoginChallenge.submit` with the code, or
        :meth:`~LoginChallenge.close` it.

        Raises:
            TermsAcceptanceRequiredError: If Skylight wants its updated terms
                accepted in a browser first.
            AuthenticationError: If the email or password was rejected, or the
                sign-in stopped somewhere unexpected.
            ApiError: If a sign-in page answered with an HTTP error.
        """
        result = await self._sign_in(interactive=True)
        if isinstance(result, Token):
            async with self._lock:
                self._accept(result)
        return result

    async def _sign_in(self, *, interactive: bool) -> Token | LoginChallenge:
        session = aiohttp.ClientSession(
            headers={"User-Agent": LOGIN_USER_AGENT}, cookie_jar=self._cookie_jar
        )
        handed_over = False
        try:
            page, landed = await self._get(session, f"{self._base_url}{_SIGN_IN_FORM}")
            if page is None:
                raise AuthenticationError(f"the sign-in page redirected to {_bare(landed)}")
            status, path, body = await self._post(
                session,
                "/auth/session",
                {
                    "authenticity_token": _form_token(page),
                    "email": self._email,
                    "password": self._password,
                },
                referer=_SIGN_IN_FORM,
            )
            step = _bare(path)
            if step == _SIGNED_IN:
                return await self._authorize(session)
            if step is not None and step.startswith(_SIGN_IN_FORM):
                raise AuthenticationError("Skylight rejected the email or password")
            if path is not None and step is not None and step.startswith(_CHALLENGE):
                if not interactive:
                    raise VerificationRequiredError(
                        "Skylight wants the verification code it emails; sign in again"
                        " with start_login() to enter it"
                    )
                # GETting the start URL is what sends the email.
                form = await self._load_form(session, urljoin(f"{self._base_url}/", path))
                handed_over = True
                return LoginChallenge(self, session, form)
            if step is not None and step.startswith(_TERMS):
                # Seen live on 2026-12-08: updated terms block every sign-in,
                # headless or not, until someone accepts them in a browser.
                raise TermsAcceptanceRequiredError(_TERMS_MESSAGE)
            if path is None and _PASSWORD_FIELD_RE.search(body or ""):
                # The form re-rendered rather than redirecting: still a refusal.
                raise AuthenticationError("Skylight rejected the email or password")
            if path is None and status >= 400:
                raise ApiError(status, f"/auth/session returned HTTP {status}")
            raise AuthenticationError(
                f"sign-in stopped at an unexpected step (HTTP {status}"
                + (f" redirect to {step})" if step else ")")
            )
        finally:
            if not handed_over:
                await session.close()

    def _path(self, location: str, base: str) -> str:
        """Return a same-origin redirect's path; refuse any other redirect."""
        if not location:
            raise AuthenticationError("sign-in redirect carried no Location header")
        target = urlsplit(urljoin(base, location))
        origin = urlsplit(self._base_url)
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
            raise AuthenticationError("sign-in redirected off Skylight; refusing to follow")
        return target.path + (f"?{target.query}" if target.query else "")

    async def _get(self, session: aiohttp.ClientSession, url: str) -> tuple[str | None, str]:
        """GET a page without following redirects: (body, its path) or (None, redirect path)."""
        async with session.get(url, allow_redirects=False, timeout=self._timeout) as resp:
            if resp.status in _REDIRECT_STATUSES:
                return None, self._path(resp.headers.get("Location", ""), url)
            if resp.status >= 400:
                # An outage or an edge block, not a verdict on the password.
                raise ApiError(resp.status, f"{urlsplit(url).path} returned HTTP {resp.status}")
            return await resp.text(), urlsplit(url).path

    async def _post(
        self,
        session: aiohttp.ClientSession,
        path: str,
        data: dict[str, str],
        *,
        referer: str,
    ) -> tuple[int, str | None, str | None]:
        """POST a form: (status, redirect path or None, body when not a redirect)."""
        url = f"{self._base_url}{path}"
        async with session.post(
            url,
            data=data,
            allow_redirects=False,
            timeout=self._timeout,
            headers={"Origin": self._base_url, "Referer": f"{self._base_url}{referer}"},
        ) as resp:
            if resp.status in _REDIRECT_STATUSES:
                return resp.status, self._path(resp.headers.get("Location", ""), url), None
            return resp.status, None, await resp.text()

    async def _load_form(self, session: aiohttp.ClientSession, url: str) -> str:
        """Follow same-origin redirects to the code form and return its CSRF token."""
        for _ in range(4):
            page, path = await self._get(session, url)
            if page is not None:
                return _form_token(page)
            if path.startswith(_SIGN_IN_FORM):
                raise ChallengeExpiredError(
                    "Skylight ended the sign-in before the code was entered"
                )
            url = urljoin(f"{self._base_url}/", path)
        raise AuthenticationError("too many redirects loading the verification-code form")

    async def _authorize(self, session: aiohttp.ClientSession) -> Token:
        """Trade the signed-in session for an authorization code, then tokens."""
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(24)
        url = f"{self._base_url}/oauth/authorize"
        params: dict[str, str] | None = {
            "client_id": CLIENT_ID,
            "response_type": "code",
            "scope": SCOPE,
            "redirect_uri": REDIRECT_URI,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        code = None
        for _ in range(4):
            async with session.get(
                url, params=params, allow_redirects=False, timeout=self._timeout
            ) as resp:
                location = resp.headers.get("Location", "")
                if resp.status >= 500:
                    raise ApiError(resp.status, f"/oauth/authorize returned HTTP {resp.status}")
                if resp.status not in _REDIRECT_STATUSES or not location:
                    raise AuthenticationError(
                        f"/oauth/authorize answered HTTP {resp.status} without a code"
                    )
                target = urljoin(str(resp.url), location)
            if target.startswith(REDIRECT_URI):
                query = parse_qs(urlsplit(target).query)
                if error := query.get("error"):
                    raise AuthenticationError(f"authorization denied: {error[0]}")
                if query.get("state", [None])[0] != state:
                    raise AuthenticationError("OAuth state mismatch; aborting sign-in")
                code = query.get("code", [None])[0]
                break
            url, params = urljoin(f"{self._base_url}/", self._path(location, url)), None
        if not code:
            raise AuthenticationError("/oauth/authorize did not return an authorization code")

        return await self._exchange(
            session,
            {
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "scope": SCOPE,
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
                # Sent as the web app does; the fingerprint is what Skylight
                # recognizes a device by.
                "skylight_api_client_device_fingerprint": self._device_fingerprint,
                "skylight_api_client_device_platform": "web",
                "skylight_api_client_device_name": self._device_name,
                "skylight_api_client_device_os_version": "unknown",
                "skylight_api_client_device_app_version": "unknown",
                "skylight_api_client_device_hardware": self._device_name,
                "source": "js-mobile",
            },
        )


class LoginChallenge:
    """A sign-in paused at Skylight's emailed-code form.

    Returned by :meth:`SkylightAuth.start_login`; not meant to be constructed
    directly. Holds the session that passed the password step.
    """

    def __init__(self, auth: SkylightAuth, session: aiohttp.ClientSession, form_token: str) -> None:
        self._auth = auth
        self._session = session
        self._form_token = form_token

    async def submit(self, code: str) -> Token:
        """Send the code; return the token and hand it to the auth object.

        Raises:
            InvalidVerificationCodeError: If the code was refused. The challenge
                stays open for another try.
            ChallengeExpiredError: If Skylight ended the sign-in. The challenge
                is closed; start again with :meth:`SkylightAuth.start_login`.
            TermsAcceptanceRequiredError: If Skylight wants its updated terms
                accepted first. The challenge is closed.
        """
        if self._session.closed:
            raise ChallengeExpiredError("this login challenge is already closed")
        code = re.sub(r"\s+", "", code or "")
        if not _CODE_RE.fullmatch(code):
            raise InvalidVerificationCodeError("the code Skylight emails is six digits")
        auth = self._auth
        status, path, _ = await auth._post(
            self._session,
            _CHALLENGE,
            {"authenticity_token": self._form_token, "code": code},
            referer=f"{_CHALLENGE}/new",
        )
        step = _bare(path)
        if path is not None and step is not None and step.startswith(_CHALLENGE):
            # A wrong code redirects back to the form, with a fresh CSRF token.
            await self._reload_form(urljoin(f"{auth._base_url}/", path))
            raise InvalidVerificationCodeError("Skylight did not accept that code")
        if step is not None and step.startswith(_SIGN_IN_FORM):
            await self.close()
            raise ChallengeExpiredError("Skylight ended the sign-in before the code was accepted")
        if step is not None and step.startswith(_TERMS):
            await self.close()
            raise TermsAcceptanceRequiredError(_TERMS_MESSAGE)
        if step is None:
            if status >= 400:
                raise ApiError(status, f"{_CHALLENGE} returned HTTP {status}")
            raise AuthenticationError(
                f"the verification step answered HTTP {status} instead of redirecting"
            )
        # Verified live, a right code lands on /auth/session/success. Any other
        # same-origin landing is tried too: if the session is signed in,
        # authorize hands out a code; if not, it says so.
        try:
            token = await auth._authorize(self._session)
            async with auth._lock:
                auth._accept(token)
        finally:
            await self.close()
        return token

    async def resend(self) -> None:
        """Ask Skylight to email a new code.

        Raises:
            ChallengeExpiredError: If Skylight ended the sign-in. The challenge
                is closed; start again with :meth:`SkylightAuth.start_login`.
        """
        if self._session.closed:
            raise ChallengeExpiredError("this login challenge is already closed")
        await self._reload_form(f"{self._auth._base_url}{_CHALLENGE}/start?resend=true")

    async def _reload_form(self, url: str) -> None:
        """Pick up the code form's fresh CSRF token, or close if Skylight gave up."""
        try:
            self._form_token = await self._auth._load_form(self._session, url)
        except ChallengeExpiredError:
            await self.close()
            raise

    async def close(self) -> None:
        """Drop the half-signed-in session."""
        if not self._session.closed:
            await self._session.close()
