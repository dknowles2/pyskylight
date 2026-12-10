"""Exceptions raised by pyskylight."""

from __future__ import annotations

from typing import Any

__all__ = [
    "SkylightError",
    "AuthenticationError",
    "VerificationRequiredError",
    "InvalidVerificationCodeError",
    "ChallengeExpiredError",
    "TermsAcceptanceRequiredError",
    "NotAuthorizedError",
    "NotFoundError",
    "RateLimitError",
    "ApiError",
]


class SkylightError(Exception):
    """Base class for all errors raised by pyskylight."""


class AuthenticationError(SkylightError):
    """Raised when the login flow could not produce an access token.

    This means the credentials were rejected, or the login flow changed shape.
    """


class VerificationRequiredError(AuthenticationError):
    """Raised when Skylight wants the code it emails and nobody is there to type it.

    Nothing has been emailed yet: sign in with
    :meth:`~pyskylight.auth.SkylightAuth.start_login` to be sent one.
    """


class InvalidVerificationCodeError(AuthenticationError):
    """Raised when Skylight refuses a code. The challenge is open for another try."""


class ChallengeExpiredError(AuthenticationError):
    """Raised when Skylight ends a half-finished sign-in, which has to start again."""


class TermsAcceptanceRequiredError(AuthenticationError):
    """Raised when Skylight wants its updated terms accepted before any sign-in.

    Only the account holder can do that, in a browser.
    """


class ApiError(SkylightError):
    """Raised when the API returns an unsuccessful HTTP status.

    Attributes:
        status: The HTTP status code.
        message: The API's explanation, or the HTTP reason phrase if it gave
            none. This is what :func:`str` shows.
        errors: The individual complaints behind ``message``, normalized to
            strings. The API reports a per-field rejection as a mapping —
            ``{"instance_date": ["must be blank"]}`` — and a whole-request one
            as a list; both arrive here as ``["instance_date must be blank"]``.
        url: The URL that was requested.
    """

    def __init__(
        self,
        status: int,
        message: str,
        *,
        errors: list[Any] | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.errors = errors or []
        self.url = url


class NotAuthorizedError(ApiError):
    """Raised on HTTP 401/403. The token is missing, expired, or insufficient."""


class NotFoundError(ApiError):
    """Raised on HTTP 404."""


class RateLimitError(ApiError):
    """Raised on HTTP 429."""
