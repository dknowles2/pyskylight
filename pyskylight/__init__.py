"""pyskylight: an async Python client for the (unofficial) Skylight API.

Example:
    >>> import asyncio
    >>> from pyskylight import PasswordAuth, Skylight
    >>>
    >>> async def main() -> None:
    ...     async with Skylight(PasswordAuth("me@example.com", "hunter2")) as skylight:
    ...         frame = (await skylight.get_frames())[0]
    ...         for chore in await skylight.get_chores(frame.id):
    ...             print(chore.summary, chore.start, chore.completed)
    >>> asyncio.run(main())  # doctest: +SKIP

Skylight does not endorse this project and has no connection to it. We learned
how the API works by watching the traffic of the Skylight app. The API can
change without notice.

"""

from __future__ import annotations

from importlib.metadata import version

from .auth import (
    Auth,
    LoginChallenge,
    PasswordAuth,
    SkylightAuth,
    TokenAuth,
    authorize_url,
    exchange_authorization_code,
    exchange_refresh_token,
    extract_code,
    pkce_pair,
)
from .client import Skylight
from .exceptions import (
    ApiError,
    AuthenticationError,
    ChallengeExpiredError,
    InvalidVerificationCodeError,
    NotAuthorizedError,
    NotFoundError,
    RateLimitError,
    SkylightError,
    TermsAcceptanceRequiredError,
    VerificationRequiredError,
)
from .jsonapi import ApiObject, Document
from .models import (
    Alarm,
    ApplyTo,
    CalendarEvent,
    Category,
    Chore,
    ChoreGroups,
    ChoreStatus,
    Device,
    Frame,
    ListItem,
    ListItemStatus,
    ListKind,
    NightlightColor,
    Nudge,
    NudgeDelivery,
    Reward,
    RewardPoint,
    SkylightList,
    SourceCalendar,
    TaskBoxItem,
    Token,
    User,
    VoiceKind,
)

__version__ = version("pyskylight")

__all__ = [
    "Alarm",
    "ApiError",
    "ApiObject",
    "ApplyTo",
    "Auth",
    "AuthenticationError",
    "CalendarEvent",
    "Category",
    "ChallengeExpiredError",
    "Chore",
    "ChoreGroups",
    "ChoreStatus",
    "Device",
    "Document",
    "Frame",
    "InvalidVerificationCodeError",
    "ListItem",
    "ListItemStatus",
    "ListKind",
    "LoginChallenge",
    "NightlightColor",
    "NotAuthorizedError",
    "NotFoundError",
    "Nudge",
    "NudgeDelivery",
    "PasswordAuth",
    "RateLimitError",
    "Reward",
    "RewardPoint",
    "Skylight",
    "SkylightAuth",
    "SkylightError",
    "SkylightList",
    "SourceCalendar",
    "TaskBoxItem",
    "TermsAcceptanceRequiredError",
    "Token",
    "TokenAuth",
    "User",
    "VerificationRequiredError",
    "VoiceKind",
    "__version__",
    "authorize_url",
    "exchange_authorization_code",
    "exchange_refresh_token",
    "extract_code",
    "pkce_pair",
]
