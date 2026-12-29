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
    """Raised when the login does not give an access token.

    Either Skylight rejected the email or password, or the login process changed.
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
    """Raised when the API returns an HTTP error status.

    Attributes:
        status: The HTTP status code.
        message: The error message from the API. If the API gives no message,
            this is the HTTP reason phrase. :func:`str` shows this text.
        errors: The separate errors in ``message``, as a list of strings. If an
            error is about one field, the string starts with the field name. For
            example, ``{"instance_date": ["must be blank"]}`` becomes
            ``["instance_date must be blank"]``.
        url: The URL of the request.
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
    """Raised on HTTP 401/403. The token is missing, expired, or not permitted."""


class NotFoundError(ApiError):
    """Raised on HTTP 404."""


class RateLimitError(ApiError):
    """Raised on HTTP 429."""
