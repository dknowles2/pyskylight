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
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import re
import secrets
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp

from .const import (
    BASE_URL,
    CLIENT_ID,
    DEFAULT_TIMEOUT,
    REDIRECT_URI,
    SCOPE,
    TOKEN_EXPIRY_MARGIN,
    USER_AGENT,
)
from .exceptions import AuthenticationError
from .models import Token

__all__ = ["Auth", "TokenAuth", "PasswordAuth"]

_CSRF_RE = re.compile(
    r"""<meta[^>]+name=["']csrf-token["'][^>]+content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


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

    async def __aenter__(self) -> PasswordAuth:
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
            if self._token is None:
                self._token = await self._login()
            elif self._needs_refresh(self._token):
                self._token = await self._refresh_or_login(self._token)
            return self._token.access_token

    async def refresh(self) -> str:
        """Get a new access token. Use the refresh token if possible, or log in again."""
        async with self._lock:
            self._token = await self._refresh_or_login(self._token)
            return self._token.access_token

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
                raise AuthenticationError(
                    f"token endpoint returned HTTP {resp.status}"
                    + (f": {detail}" if detail else "")
                )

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
