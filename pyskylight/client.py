"""Async client for the (unofficial) Skylight API."""

from __future__ import annotations

import asyncio
import dataclasses
import json as json_mod
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import date, datetime
from types import TracebackType
from typing import Any

import aiohttp

from .auth import Auth
from .const import (
    API_PREFIX,
    API_VERSION,
    BASE_URL,
    DEFAULT_TIMEOUT,
    ETAG_CACHE_MAX_ENTRIES,
    NUDGE_API_VERSION,
    UPLOAD_TIMEOUT,
    USER_AGENT,
    WEB_ORIGIN,
    WEB_REFERER,
)
from .exceptions import (
    ApiError,
    NotAuthorizedError,
    NotFoundError,
    RateLimitError,
    SkylightError,
)
from .jsonapi import Document
from .models import (
    Alarm,
    CalendarEvent,
    Category,
    Chore,
    ChoreGroups,
    ChoreStatus,
    Device,
    Frame,
    ListItem,
    MealCategory,
    MealSitting,
    Message,
    MessagePage,
    Nudge,
    NudgeDelivery,
    Recipe,
    Reward,
    RewardPoint,
    SkylightList,
    SourceCalendar,
    TaskBoxItem,
    User,
    VoiceKind,
)
from .upload import build_s3_put_url, sigv4_sign

_LOGGER = logging.getLogger(__name__)

__all__ = ["Skylight"]

#: Decoded JSON from an endpoint whose response format we do not know yet.
_JSON = Any

_INT_ID_RE = re.compile(r"[1-9][0-9]*")
_EXT_RE = re.compile(r"^[a-z0-9]{1,10}$")
_PATH_RE = re.compile(r"\A/api(?:/[A-Za-z0-9_-]+)+\Z")


def _validate_path(path: str) -> str:
    """Validate that ``path`` is a safe ``/api/...`` path with no traversal or query."""
    if not isinstance(path, str) or not _PATH_RE.fullmatch(path):
        raise ValueError(f"refusing to request unsafe API path: {path!r}")
    return path


def _body_hint(text: str) -> str:
    """Describe a non-JSON body by byte size and class only, never by content."""
    first = text.lstrip("\ufeff \t\r\n")[:1]
    size = len(text.encode("utf-8", errors="replace"))
    if first == "<":
        return f"HTML ({size} bytes)"
    if first in ("{", "["):
        return f"malformed JSON ({size} bytes)"
    return f"non-JSON text ({size} bytes)"


#: Headers that gate delivery on Messages (nudges) routes.
_NUDGE_HEADERS: Mapping[str, str] = {
    "User-Agent": USER_AGENT,
    "Skylight-Api-Version": NUDGE_API_VERSION,
    "Origin": WEB_ORIGIN,
    "Referer": WEB_REFERER,
}


def _nudge_deliver_at(value: datetime | str) -> str:
    """Validate that ``deliver_at`` is an offset-aware ISO 8601 timestamp."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "deliver_at must be timezone-aware (naive timestamps are stored as UTC)"
            )
        return value.isoformat()
    if not isinstance(value, str) or not value.strip():
        raise ValueError("deliver_at must be an offset-aware ISO 8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as err:
        raise ValueError(f"deliver_at is not a valid ISO 8601 timestamp: {value!r}") from err
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("deliver_at must include a timezone offset (such as Z or -05:00)")
    return value


def _nudge_category_id(value: Any, field_name: str) -> int:
    """Convert one category id to a positive integer as required by the nudges API."""
    if isinstance(value, int) and not isinstance(value, bool):
        if value > 0:
            return value
        raise ValueError(f"{field_name} must be a positive integer category id, got {value!r}")
    if isinstance(value, str) and _INT_ID_RE.fullmatch(value):
        return int(value)
    raise ValueError(f"{field_name} must be a positive integer category id, got {value!r}")


def _nudge_category_ids(values: Any) -> list[int]:
    """Validate and convert ``category_ids`` to a list of positive integers."""
    if isinstance(values, (str, bytes, bytearray, memoryview)) or not isinstance(values, Sequence):
        raise ValueError("category_ids must be a sequence of positive integer category ids")
    return [_nudge_category_id(v, "category_ids") for v in values]


def _nudge_device_ids(values: Any) -> list[str]:
    """Validate and convert ``device_ids`` to a list of non-empty strings."""
    if isinstance(values, (str, bytes, bytearray, memoryview)) or not isinstance(values, Sequence):
        raise ValueError("device_ids must be a sequence of device ids")
    out: list[str] = []
    for value in values:
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise ValueError(f"device_ids entry must be a string or int, got {value!r}")
        if isinstance(value, int) and value <= 0:
            raise ValueError(f"device_ids integer entry must be positive, got {value!r}")
        text = str(value).strip()
        if not text:
            raise ValueError("device_ids entries must not be blank")
        out.append(text)
    return out


def _nudge_voice_kind(value: Any) -> str:
    """Validate ``voice_kind`` against the values the API accepts."""
    if not isinstance(value, str) or value not in VoiceKind.ALL:
        allowed = ", ".join(VoiceKind.ALL)
        raise ValueError(f"voice_kind must be one of {allowed}; got {value!r}")
    return value


def _nudge_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a bool, got {value!r}")
    return value


def _nudge_rrule(value: Any) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"rrule must be a string or None, got {value!r}")
    return value


def _validate_id_list(values: Any, field_name: str) -> list[str]:
    """Validate and normalize a non-empty sequence of record ids to strings."""
    if isinstance(values, (str, bytes, bytearray, memoryview)) or not isinstance(values, Sequence):
        raise ValueError(f"{field_name} must be a sequence of ids")
    out: list[str] = []
    for item in values:
        if not isinstance(item, (str, int)) or isinstance(item, bool):
            raise ValueError(f"{field_name} entry must be a string or int, got {item!r}")
        if isinstance(item, int) and item <= 0:
            raise ValueError(f"{field_name} integer entry must be positive, got {item!r}")
        text = str(item).strip()
        if not text:
            raise ValueError(f"{field_name} entries must not be blank")
        out.append(text)
    if not out:
        raise ValueError(f"{field_name} must be a non-empty sequence of ids")
    return out


def _validate_frame_ids(frame_ids: Any) -> list[str]:
    """Validate and normalize a non-empty sequence of frame ids to strings."""
    return _validate_id_list(frame_ids, "frame_ids")


def _normalize_etag(etag: Any) -> str:
    """Validate an S3 strong ETag and return the bare unquoted token."""
    if not isinstance(etag, str):
        raise ValueError(f"etag must be a string, got {etag!r}")
    trimmed = etag.strip()
    if trimmed.startswith(("W/", "w/")):
        raise ValueError(f"weak ETag is not supported: {etag!r}")
    if len(trimmed) >= 2 and trimmed[0] == '"' and trimmed[-1] == '"':
        trimmed = trimmed[1:-1].strip()
    if not trimmed or '"' in trimmed or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in trimmed):
        raise ValueError(f"invalid ETag value: {etag!r}")
    return trimmed


def _fmt(value: Any) -> str:
    """Convert a query parameter to the format that the API expects."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple, set)):
        return ",".join(_fmt(v) for v in value)
    return str(value)


def _fmt_date(value: date | str) -> str:
    """Convert a date, datetime, or string to a ``YYYY-MM-DD`` date string."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _params(**kwargs: Any) -> dict[str, str]:
    """Remove ``None`` values and convert the other values to strings."""
    return {k: _fmt(v) for k, v in kwargs.items() if v is not None}


def _as_list(value: Sequence[str] | str | None) -> list[str] | None:
    """Convert an RRULE argument to a list, because the API expects a list."""
    if value is None:
        return None
    return [value] if isinstance(value, str) else list(value)


def _body(**kwargs: Any) -> _JSON:
    """Remove ``None`` values from a request body."""
    return {k: v for k, v in kwargs.items() if v is not None}


class Skylight:
    """An async Skylight API client.

    Args:
        auth: Supplies the bearer token. See :class:`~pyskylight.auth.PasswordAuth`
            and :class:`~pyskylight.auth.TokenAuth`.
        session: An existing :class:`aiohttp.ClientSession` to use. If you do
            not supply one, the client creates its own and closes it.
        base_url: Use a different API host. This is useful for tests.
        timeout: Time limit for each request, in seconds.

    Example:
        >>> async with Skylight(PasswordAuth(email, password)) as skylight:
        ...     frames = await skylight.get_frames()
        ...     chores = await skylight.get_chores(frames[0].id)

    For some endpoints, we do not know the response format yet. The methods for
    these endpoints return the decoded JSON without changes.
    """

    def __init__(
        self,
        auth: Auth,
        *,
        session: aiohttp.ClientSession | None = None,
        base_url: str = BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._auth = auth
        self._session = session
        self._owns_session = session is None
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._etags: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[str, str]] = {}

    # ---------------------------------------------------------------- requests

    async def __aenter__(self) -> Skylight:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the auth handler, and the session if this client created it."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        if self._owns_session:
            self._session = None
        await self._auth.close()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            if not self._owns_session:
                raise SkylightError("the supplied aiohttp session is closed")
            self._session = aiohttp.ClientSession()
        return self._session

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Skylight-Api-Version": API_VERSION,
        }

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        cacheable: bool = False,
    ) -> Any:
        """Send an authenticated request to any API path.

        Args:
            method: HTTP method.
            path: Path on the API host, for example ``/api/frames``.
            params: Query parameters. The values must be strings.
            json: Request body, which is sent as JSON.
            headers: Optional extra headers merged over the default request headers.
            cacheable: If ``True`` on a ``GET``, send ``If-None-Match`` and
                replay the cached body on HTTP ``304``.

        Returns:
            The decoded JSON body, or ``None`` if the response is empty.

        Raises:
            ValueError: If ``path`` is not a safe ``/api/...`` path.
            AuthenticationError: If the API rejected the token and the auth handler
                could not get a new one.
            NotAuthorizedError: On 401/403, after one attempt to get a new token.
            NotFoundError: On 404.
            RateLimitError: On 429.
            ApiError: On any other error status or non-JSON 2xx response.
            SkylightError: On transport or timeout errors.
        """
        _validate_path(path)
        token = await self._auth.access_token()
        result = await self._send(
            method, path, token, params, json, headers=headers, cacheable=cacheable
        )
        if result is not _RETRY:
            return result
        # The API rejected the token. Get a new token and try one more time.
        token = await self._auth.refresh_if_stale(token)
        result = await self._send(
            method,
            path,
            token,
            params,
            json,
            headers=headers,
            cacheable=cacheable,
            allow_retry=False,
        )
        return None if result is _RETRY else result

    async def _send(
        self,
        method: str,
        path: str,
        token: str,
        params: Mapping[str, str] | None,
        json: Any,
        *,
        headers: Mapping[str, str] | None = None,
        cacheable: bool = False,
        allow_retry: bool = True,
    ) -> Any:
        _validate_path(path)
        url = f"{self._base_url}{path}"
        started = time.monotonic()
        req_headers = self._headers(token)
        if headers:
            lower_map = {k.lower(): k for k in req_headers}
            for key, value in headers.items():
                if existing := lower_map.get(key.lower()):
                    del req_headers[existing]
                req_headers[key] = value
                lower_map[key.lower()] = key

        cache_key: tuple[str, tuple[tuple[str, str], ...]] | None = None
        sent_cached: tuple[str, str] | None = None
        if cacheable and method.upper() == "GET" and not headers:
            cache_key = (path, tuple(sorted(params.items())) if params else ())
            if (cached := self._etags.get(cache_key)) is not None:
                sent_cached = cached
                req_headers["If-None-Match"] = cached[0]

        try:
            async with self._get_session().request(
                method,
                url,
                params=dict(params) if params else None,
                json=json,
                headers=req_headers,
                timeout=self._timeout,
            ) as resp:
                # Do not log bodies or headers. Bodies contain private data, such as
                # chores and calendar events. Headers contain the access token. Users
                # paste this log into bug reports.
                _LOGGER.debug(
                    "%s %s -> %s in %dms",
                    method,
                    path,
                    resp.status,
                    (time.monotonic() - started) * 1000,
                )
                if resp.status == 204:
                    if cache_key is not None:
                        self._etags.pop(cache_key, None)
                    return None
                if resp.status == 304:
                    if sent_cached is not None:
                        if cache_key is not None and cache_key in self._etags:
                            entry = self._etags.pop(cache_key)
                            self._etags[cache_key] = entry
                        return json_mod.loads(sent_cached[1])
                    return None

                text = await resp.text(errors="replace")
                if resp.status < 400:
                    if not text.strip():
                        if cache_key is not None:
                            self._etags.pop(cache_key, None)
                        return None
                    try:
                        body = json_mod.loads(text)
                    except ValueError as err:
                        raise ApiError(
                            resp.status,
                            f"unexpected non-JSON response ({_body_hint(text)})",
                            url=url,
                        ) from err
                    if cache_key is not None and 200 <= resp.status < 300:
                        etag = (resp.headers.get("ETag") or "").strip()
                        if etag:
                            if cache_key in self._etags:
                                del self._etags[cache_key]
                            elif len(self._etags) >= ETAG_CACHE_MAX_ENTRIES:
                                del self._etags[next(iter(self._etags))]
                            self._etags[cache_key] = (etag, text)
                        else:
                            self._etags.pop(cache_key, None)
                    return body

                if resp.status in (401, 403) and allow_retry:
                    return _RETRY

                error_body: Any = None
                if text.strip():
                    try:
                        error_body = json_mod.loads(text)
                    except ValueError:
                        error_body = None

                raw_errors = error_body.get("errors") if isinstance(error_body, dict) else None
                errors = _flatten_errors(raw_errors) or None
                message = _error_message(error_body) or resp.reason or "request failed"
                error_type: type[ApiError] = ApiError
                if resp.status in (401, 403):
                    error_type = NotAuthorizedError
                elif resp.status == 404:
                    error_type = NotFoundError
                elif resp.status == 429:
                    error_type = RateLimitError
                raise error_type(resp.status, message, errors=errors, url=url)
        except (TimeoutError, aiohttp.ClientError) as err:
            detail = str(err) or type(err).__name__
            raise SkylightError(f"{method} {path} failed: {detail}") from err

    async def _get(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        cacheable: bool = False,
        **params: Any,
    ) -> Any:
        return await self.request(
            "GET", path, params=_params(**params), headers=headers, cacheable=cacheable
        )

    # ------------------------------------------------------------------- user

    async def get_user(self) -> User:
        """Get the profile of the user who is logged in."""
        return User.from_response(await self._get(f"{API_PREFIX}/user") or {})

    async def update_user(self, **fields: Any) -> _JSON:
        """Update the user who is logged in."""
        return await self.request("PUT", f"{API_PREFIX}/user", json={"user": fields})

    async def update_user_profile(self, **fields: Any) -> _JSON:
        """Update profile fields of the user who is logged in."""
        return await self.request("PATCH", f"{API_PREFIX}/user/profile", json=fields)

    async def set_push_notifications(self, enabled: bool) -> _JSON:
        """Turn push notifications on or off."""
        return await self.request(
            "PATCH", f"{API_PREFIX}/user/push_toggler", json={"enabled": enabled}
        )

    async def set_marketing_emails(self, enabled: bool) -> _JSON:
        """Turn marketing emails on or off."""
        return await self.request(
            "PATCH", f"{API_PREFIX}/user/klaviyo_toggler", json={"enabled": enabled}
        )

    async def get_reminder_profile(self) -> _JSON:
        """Get reminder settings."""
        return await self._get(f"{API_PREFIX}/reminder_profile")

    async def update_reminder_profile(self, **fields: Any) -> _JSON:
        """Update reminder settings."""
        return await self.request("PUT", f"{API_PREFIX}/reminder_profile", json=fields)

    async def get_plus_access(self) -> _JSON:
        """Get Skylight Plus subscription details."""
        return await self._get(f"{API_PREFIX}/plus_access")

    # ----------------------------------------------------------------- frames

    async def get_frames(self) -> list[Frame]:
        """List all frames that the user can access."""
        return Frame.from_document(await self._get(f"{API_PREFIX}/frames", cacheable=True))

    async def get_frame(self, frame_id: str | int) -> Frame:
        """Get one frame."""
        return Frame.one_from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}", cacheable=True)
        )

    async def get_calendar_frames(self) -> list[Frame]:
        """List the frames whose calendar the user can see.

        The path looks singular, but the API returns a list of
        ``approved_viewer_frame`` resources.
        """
        return Frame.from_document(await self._get(f"{API_PREFIX}/frames/calendar"))

    async def get_photo_frames(self) -> list[Frame]:
        """List the frames whose photos the user can see."""
        return Frame.from_document(await self._get(f"{API_PREFIX}/frames/photo"))

    async def update_frame(self, frame_id: str | int, **fields: Any) -> _JSON:
        """Update frame settings.

        Warning:
            Do not use this method for display settings such as ``brightness``,
            ``sleeps_at``, ``slideshow_speed``, and ``show_caption``. The API
            returns ``200`` but does not change them. We tested this on a real
            frame. Use :meth:`update_device` instead.
        """
        return await self.request("PUT", f"{API_PREFIX}/frames/{frame_id}", json=fields)

    async def rename_frame(self, frame_id: str | int, name: str) -> _JSON:
        """Rename a frame.

        Note:
            You cannot rename a frame that has an activated display. The API
            returns ``422 Contact help@myskylight.com to rename this device``.
            You can rename a frame that has no display.
        """
        return await self.request(
            "PUT", f"{API_PREFIX}/frames/{frame_id}/rename", json={"name": name}
        )

    async def get_household_config(self, frame_id: str | int) -> _JSON:
        """Get the household configuration of the frame."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/household_config")

    async def update_household_config(self, frame_id: str | int, **fields: Any) -> _JSON:
        """Update the household configuration of the frame."""
        return await self.request(
            "PATCH", f"{API_PREFIX}/frames/{frame_id}/household_config", json=fields
        )

    async def get_frame_users(self, frame_id: str | int) -> _JSON:
        """List the users who have access to a frame."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/users")

    # ------------------------------------------------------------- categories

    async def get_categories(
        self, frame_id: str | int, *, include_profiles: bool | None = None
    ) -> list[Category]:
        """List family member profiles on a frame."""
        return Category.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/categories",
                cacheable=True,
                include_profiles=include_profiles,
            )
        )

    async def get_category(self, frame_id: str | int, category_id: str | int) -> Category:
        """Get one family member profile."""
        return Category.one_from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/categories/{category_id}")
        )

    async def create_category(
        self,
        frame_id: str | int,
        label: str,
        color: str,
        **attributes: Any,
    ) -> Category:
        """Create a family member profile.

        Args:
            frame_id: The frame to create the profile on.
            label: The name to show for the profile.
            color: Hex color, for example ``"#00526D"``. The API accepts only the
                colors that :meth:`get_colors` returns.
            **attributes: Any other profile attributes, sent without changes.
        """
        return Category.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/categories",
                json=_body(label=label, color=color, **attributes),
            )
        )

    async def update_category(
        self, frame_id: str | int, category_id: str | int, **attributes: Any
    ) -> Category:
        """Update a family member profile."""
        return Category.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/categories/{category_id}",
                json=dict(attributes),
            )
        )

    async def delete_category(self, frame_id: str | int, category_id: str | int) -> None:
        """Delete a family member profile."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/categories/{category_id}")

    # ----------------------------------------------------------------- chores

    async def get_chores(
        self,
        frame_id: str | int,
        *,
        after: date | str | None = None,
        before: date | str | None = None,
        include_late: bool | None = None,
        include_up_for_grabs: bool | None = None,
        linked_to_profile: bool = False,
    ) -> list[Chore]:
        """List chore occurrences for a frame within a date range.

        Args:
            frame_id: The frame to query.
            after: First date to include.
            before: Last date to include.
            include_late: Also include overdue occurrences from before ``after``.
            include_up_for_grabs: Also include unclaimed up-for-grabs chores.
            linked_to_profile: Include only chores that are linked to a family profile.
        """
        return Chore.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/chores",
                after=after,
                before=before,
                include_late=include_late,
                include_up_for_grabs=include_up_for_grabs,
                filter="linked_to_profile" if linked_to_profile else None,
            )
        )

    async def get_all_chores(self, frame_id: str | int, **params: Any) -> ChoreGroups:
        """Get all chores, in groups that show when they are due.

        This endpoint does not return a JSON:API document. The groups are
        ``late``, ``today``, ``today_timed``, ``any_day``, and ``future``.
        Routines are separate, but have the same groups. See
        :class:`~pyskylight.models.ChoreGroups`.
        """
        return ChoreGroups.from_response(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/chores/all", **params)
        )

    async def search_chores(self, frame_id: str | int, query: str) -> list[Chore]:
        """Search chores by text."""
        return Chore.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/chores/search", q=query)
        )

    async def create_chore(
        self,
        frame_id: str | int,
        summary: str,
        category_id: str | int,
        *,
        start: date | str | None = None,
        start_time: str | None = None,
        status: str | None = None,
        recurring: bool | None = None,
        recurrence_set: Sequence[str] | str | None = None,
        **attributes: Any,
    ) -> Chore:
        """Create a chore for one family profile.

        Args:
            frame_id: The frame to create the chore on.
            summary: Chore title.
            category_id: Family profile to assign the chore to. The API rejects a
                chore with no category (``422 Category is required``). To assign
                the chore to more than one profile, use :meth:`create_chores`.
            start: Start date.
            start_time: Time of day, for example ``"10:00"``.
            status: Initial status, usually ``"pending"``.
            recurring: Whether the chore repeats.
            recurrence_set: One or more RRULE strings, for example
                ``"RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;WKST=SU"``.
            **attributes: Any other chore attributes, sent without changes.
        """
        return Chore.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/chores",
                json=_body(
                    summary=summary,
                    category_id=category_id,
                    start=_fmt(start) if start is not None else None,
                    start_time=start_time,
                    status=status,
                    recurring=recurring,
                    recurrence_set=_as_list(recurrence_set),
                    **attributes,
                ),
            )
        )

    async def create_chores(
        self,
        frame_id: str | int,
        summary: str,
        category_ids: Sequence[str | int],
        *,
        start: date | str | None = None,
        start_time: str | None = None,
        recurring: bool | None = None,
        recurrence_set: Sequence[str] | str | None = None,
        **attributes: Any,
    ) -> list[Chore]:
        """Create the same chore for several family profiles at once.

        Args:
            frame_id: The frame to create the chores on.
            summary: Chore title.
            category_ids: Family profiles to assign the chore to.
            start: Start date.
            start_time: Time of day, for example ``"10:00"``.
            recurring: Whether the chore repeats.
            recurrence_set: One or more RRULE strings.
            **attributes: Any other chore attributes, sent without changes.

        Returns:
            The created chores, one for each profile.
        """
        return Chore.from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/chores/create_multiple",
                json=_body(
                    summary=summary,
                    category_ids=[str(c) for c in category_ids],
                    start=_fmt(start) if start is not None else None,
                    start_time=start_time,
                    recurring=recurring,
                    recurrence_set=_as_list(recurrence_set),
                    **attributes,
                ),
            )
        )

    async def update_chore(
        self,
        frame_id: str | int,
        chore_id: str | int,
        *,
        apply_to: str | None = None,
        **fields: Any,
    ) -> Chore:
        """Update a chore.

        Args:
            frame_id: The frame the chore belongs to.
            chore_id: The id of the chore. Use :attr:`Chore.chore_id`, not
                :attr:`Chore.id`, which is the id of one occurrence.
            apply_to: Which occurrences of a recurring chore to update. Optional.
                See :class:`~pyskylight.models.ApplyTo`.
            **fields: Chore fields to change.
        """
        return Chore.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/chores/{chore_id}",
                json=_body(**fields, apply_to=apply_to),
            )
        )

    async def delete_chore(
        self, frame_id: str | int, chore_id: str | int, *, apply_to: str | None = None
    ) -> None:
        """Delete a chore.

        Args:
            frame_id: The frame the chore belongs to.
            chore_id: The id of the chore (:attr:`Chore.chore_id`).
            apply_to: Which occurrences of a recurring chore to delete. See
                :class:`~pyskylight.models.ApplyTo`. Do not set this for a
                one-time chore. If you do, the API returns ``400 one-time chores
                should not have a value for apply_to``.
        """
        await self.request(
            "DELETE",
            f"{API_PREFIX}/frames/{frame_id}/chores/{chore_id}",
            json=_body(apply_to=apply_to) or None,
        )

    async def delete_chores(self, frame_id: str | int, chore_ids: Sequence[str | int]) -> None:
        """Delete multiple chores at once (observed in Skylight Android 2.37.0; unverified)."""
        ids = _validate_id_list(chore_ids, "chore_ids")
        await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/chores/destroy_multiple",
            json={"ids": ids},
        )

    async def get_linked_task_group(self, frame_id: str | int, group_id: str | int) -> _JSON:
        """Get a linked task group (observed in Skylight Android 2.37.0; unverified)."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/linked_task_groups/{group_id}")

    async def move_chore(
        self,
        frame_id: str | int,
        chore_id: str | int,
        *,
        before: str | int | None = None,
        after: str | int | None = None,
    ) -> _JSON:
        """Move a chore to a position before or after another chore.

        Pass ``before`` or ``after``, but not both. The API does not accept an
        index. It rejects other values with
        ``422 position must include at least one of `before` or `after```.

        Args:
            frame_id: The frame the chore belongs to.
            chore_id: The chore to move.
            before: Put the chore immediately before the chore with this id.
            after: Put the chore immediately after the chore with this id.
        """
        if (before is None) == (after is None):
            raise ValueError("pass exactly one of `before` or `after`")
        position = {"before": str(before)} if before is not None else {"after": str(after)}
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/chores/{chore_id}/move",
            json={"position": position},
        )

    async def set_chore_status(
        self,
        frame_id: str | int,
        chore_id: str | int,
        status: str,
        *,
        instance_date: date | str | None = None,
        instance_time: str | None = None,
        completed_on: date | str | None = None,
        **fields: Any,
    ) -> Chore:
        """Mark a chore complete or pending.

        Args:
            frame_id: The frame the chore belongs to.
            chore_id: The id of the chore (:attr:`Chore.chore_id`).
            status: ``"complete"`` or ``"pending"``. The API does not accept
                ``"completed"``. See :class:`~pyskylight.models.ChoreStatus`.
            instance_date: Date of the occurrence. This is required for a
                recurring chore (``422 instance_date can't be blank``). It is not
                allowed for a one-time chore (``422 instance_date must be
                blank``).
            instance_time: Time of the occurrence, as ``"HH:MM"``. This is
                required if the chore has a time of day, because the date does
                not fully identify the occurrence. Pass
                :attr:`~pyskylight.models.Chore.start_time` without changes. If
                it is missing, the API returns ``422 instance_time can't be
                blank``.
            completed_on: Local date (``YYYY-MM-DD``) when the chore was
                completed. Omit when marking pending.
            **fields: Any other completion fields, sent without changes.

        Note:
            The type of chore determines if you must send ``category_id``. If this
            is wrong, the API returns a 422:

            * For an **assigned** chore, do not send it. The API uses the
              category of the chore.
            * For an **up-for-grabs** chore, you must send it. The chore belongs
              to nobody, so the API must record who did it. See
              :attr:`~pyskylight.models.Chore.up_for_grabs`.
        """
        if status == ChoreStatus.PENDING and completed_on is not None:
            raise ValueError("do not pass completed_on when marking a chore pending")
        return Chore.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/chores/{chore_id}/completions",
                json=_body(
                    status=status,
                    instance_date=_fmt_date(instance_date) if instance_date is not None else None,
                    instance_time=instance_time,
                    completed_on=_fmt_date(completed_on) if completed_on is not None else None,
                    **fields,
                ),
            )
        )

    async def complete_chore(
        self,
        frame_id: str | int,
        chore_id: str | int,
        *,
        instance_date: date | str | None = None,
        instance_time: str | None = None,
        completed_on: date | str | None = None,
        **fields: Any,
    ) -> Chore:
        """Mark a chore complete.

        Args:
            frame_id: The frame the chore belongs to.
            chore_id: The id of the chore (:attr:`Chore.chore_id`).
            instance_date: Date of the occurrence. This is required for a
                recurring chore, and not allowed for a one-time chore.
            instance_time: Time of the occurrence. This is required if the chore
                has a time of day. Pass
                :attr:`~pyskylight.models.Chore.start_time` without changes.
            completed_on: Local date (``YYYY-MM-DD``) when the chore was done.
            **fields: Any other completion fields.
        """
        return await self.set_chore_status(
            frame_id,
            chore_id,
            ChoreStatus.COMPLETE,
            instance_date=instance_date,
            instance_time=instance_time,
            completed_on=completed_on,
            **fields,
        )

    async def uncomplete_chore(
        self,
        frame_id: str | int,
        chore_id: str | int,
        *,
        instance_date: date | str | None = None,
        instance_time: str | None = None,
        **fields: Any,
    ) -> Chore:
        """Mark a chore pending again.

        Args:
            frame_id: The frame the chore belongs to.
            chore_id: The id of the chore (:attr:`Chore.chore_id`).
            instance_date: Date of the occurrence. This is required for a
                recurring chore, and not allowed for a one-time chore.
            instance_time: Time of the occurrence. This is required if the chore
                has a time of day. Pass
                :attr:`~pyskylight.models.Chore.start_time` without changes.
            **fields: Any other completion fields.
        """
        return await self.set_chore_status(
            frame_id,
            chore_id,
            ChoreStatus.PENDING,
            instance_date=instance_date,
            instance_time=instance_time,
            **fields,
        )

    # --------------------------------------------------------------- task box

    async def get_task_box_items(self, frame_id: str | int) -> list[TaskBoxItem]:
        """List the items in the task box (inbox) of the frame."""
        return TaskBoxItem.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/task_box/items")
        )

    async def create_task_box_item(
        self,
        frame_id: str | int,
        summary: str,
        *,
        emoji_icon: str | None = None,
        routine: bool | None = None,
        reward_points: int | None = None,
        **attributes: Any,
    ) -> TaskBoxItem:
        """Add an item to the task box."""
        return TaskBoxItem.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/task_box/items",
                json=_body(
                    summary=summary,
                    emoji_icon=emoji_icon,
                    routine=routine,
                    reward_points=reward_points,
                    **attributes,
                ),
            )
        )

    async def update_task_box_item(
        self, frame_id: str | int, item_id: str | int, **attributes: Any
    ) -> TaskBoxItem:
        """Update a task box item."""
        return TaskBoxItem.one_from_document(
            await self.request(
                "PATCH",
                f"{API_PREFIX}/frames/{frame_id}/task_box/items/{item_id}",
                json=dict(attributes),
            )
        )

    async def delete_task_box_item(self, frame_id: str | int, item_id: str | int) -> None:
        """Delete a task box item."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/task_box/items/{item_id}")

    async def get_task_notification_settings(self, frame_id: str | int) -> _JSON:
        """Get task notification settings."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/task_notification_settings")

    async def update_task_notification_settings(self, frame_id: str | int, **fields: Any) -> _JSON:
        """Update task notification settings."""
        return await self.request(
            "PATCH",
            f"{API_PREFIX}/frames/{frame_id}/task_notification_settings",
            json=fields,
        )

    # ------------------------------------------------------------------ lists

    async def get_lists(self, frame_id: str | int) -> list[SkylightList]:
        """List the frame's grocery and to-do lists.

        The result contains the ids of the items, but not the items. To get the
        items of a list, call :meth:`get_list`.
        """
        return SkylightList.from_document(await self._get(f"{API_PREFIX}/frames/{frame_id}/lists"))

    async def get_list(
        self,
        frame_id: str | int,
        list_id: str | int,
        *,
        include: Sequence[str] | str | None = None,
    ) -> SkylightList:
        """Get a list, including its items and sections.

        Args:
            frame_id: The frame the list belongs to.
            list_id: The list to fetch.
            include: Optional related resources to include (for example
                ``"list_items"``). Omitted by default for backward compatibility.
        """
        payload = await self._get(
            f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}", include=include
        )
        document = Document(payload)
        sections = document.meta.get("sections")
        return dataclasses.replace(
            SkylightList.one_from_document(payload),
            items=[ListItem.from_resource(r) for r in document.included_of("list_item")],
            sections=sections if isinstance(sections, list) else [],
        )

    async def create_list(
        self,
        frame_id: str | int,
        label: str,
        kind: str,
        color: str,
        **attributes: Any,
    ) -> SkylightList:
        """Create a list.

        Args:
            frame_id: The frame to create the list on.
            label: List name.
            kind: ``"shopping"`` or ``"to_do"``. See
                :class:`~pyskylight.models.ListKind`.
            color: Hex color, for example ``"#00526D"``. The API accepts only the
                colors that :meth:`get_colors` returns.
            **attributes: Any other list attributes, sent without changes.
        """
        return SkylightList.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/lists",
                json=_body(label=label, kind=kind, color=color, **attributes),
            )
        )

    async def update_list(
        self, frame_id: str | int, list_id: str | int, **attributes: Any
    ) -> SkylightList:
        """Update a list."""
        return SkylightList.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}",
                json=dict(attributes),
            )
        )

    async def delete_list(self, frame_id: str | int, list_id: str | int) -> None:
        """Delete a list."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}")

    async def get_list_items(self, frame_id: str | int, list_id: str | int) -> list[ListItem]:
        """Get the items in a list."""
        return ListItem.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}/list_items")
        )

    async def create_list_item(
        self,
        frame_id: str | int,
        list_id: str | int,
        label: str,
        *,
        section: str | None = None,
        **attributes: Any,
    ) -> ListItem:
        """Add an item to a list."""
        return ListItem.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}/list_items",
                json=_body(label=label, section=section, **attributes),
            )
        )

    async def update_list_item(
        self,
        frame_id: str | int,
        list_id: str | int,
        item_id: str | int,
        **attributes: Any,
    ) -> ListItem:
        """Update a list item."""
        return ListItem.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}/list_items/{item_id}",
                json=dict(attributes),
            )
        )

    async def set_list_item_status(
        self, frame_id: str | int, list_id: str | int, item_id: str | int, status: str
    ) -> ListItem:
        """Check or uncheck a list item.

        Args:
            frame_id: The frame the list belongs to.
            list_id: The list the item belongs to.
            item_id: The item to update.
            status: See :class:`~pyskylight.models.ListItemStatus`.
        """
        return await self.update_list_item(frame_id, list_id, item_id, status=status)

    async def delete_list_item(
        self, frame_id: str | int, list_id: str | int, item_id: str | int
    ) -> None:
        """Delete a list item."""
        await self.request(
            "DELETE", f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}/list_items/{item_id}"
        )

    async def delete_list_items(
        self, frame_id: str | int, list_id: str | int, item_ids: Sequence[str | int]
    ) -> None:
        """Delete more than one list item."""
        await self.request(
            "DELETE",
            f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}/list_items/bulk_destroy",
            json={"ids": [str(i) for i in item_ids]},
        )

    async def move_list_item(
        self,
        frame_id: str | int,
        list_id: str | int,
        item_id: str | int,
        **fields: Any,
    ) -> _JSON:
        """Move a list item to a new position."""
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}/list_items/{item_id}/move",
            json=fields,
        )

    async def move_list_items_to_section(
        self,
        frame_id: str | int,
        list_id: str | int,
        item_ids: Sequence[str | int],
        section: str,
    ) -> _JSON:
        """Move one or more list items to a section."""
        return await self.request(
            "PUT",
            f"{API_PREFIX}/frames/{frame_id}/lists/{list_id}/list_items/bulk_update_section",
            json={"ids": [str(i) for i in item_ids], "section": section},
        )

    # -------------------------------------------------------- calendar events

    async def get_calendar_events(
        self,
        frame_id: str | int,
        date_min: date | str,
        date_max: date | str,
        *,
        timezone: str | None = None,
        include: Sequence[str] | str | None = None,
    ) -> list[CalendarEvent]:
        """List calendar events in a date range.

        Args:
            frame_id: The frame to query.
            date_min: Start of the range.
            date_max: End of the range.
            timezone: IANA time zone name, for example ``"America/Los_Angeles"``. The API
                uses it to find the start and end of all-day events.
            include: Related resources to include in the response, for example
                ``["categories", "calendar_account"]``.
        """
        return CalendarEvent.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/calendar_events",
                date_min=date_min,
                date_max=date_max,
                timezone=timezone,
                include=include,
            )
        )

    async def create_calendar_event(self, frame_id: str | int, **fields: Any) -> CalendarEvent:
        """Create a calendar event."""
        return CalendarEvent.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/calendar_events",
                json=dict(fields),
            )
        )

    async def update_calendar_event(
        self, frame_id: str | int, event_id: str | int, **fields: Any
    ) -> CalendarEvent:
        """Update a calendar event."""
        return CalendarEvent.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/calendar_events/{event_id}",
                json=dict(fields),
            )
        )

    async def delete_calendar_event(self, frame_id: str | int, event_id: str | int) -> None:
        """Delete a calendar event."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/calendar_events/{event_id}")

    async def search_calendar_events(self, frame_id: str | int, query: str) -> list[CalendarEvent]:
        """Search calendar events by text."""
        return CalendarEvent.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/calendar_events/search", q=query)
        )

    async def get_countdowns(self, frame_id: str | int, timezone: str) -> list[CalendarEvent]:
        """List countdown events.

        Args:
            frame_id: The frame to query.
            timezone: IANA time zone name. You can usually pass
                :attr:`Frame.timezone`. If it is missing, the API returns
                ``422 Timezone is required``.
        """
        return CalendarEvent.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/calendar_events/countdowns",
                timezone=timezone,
            )
        )

    async def get_source_calendars(self, frame_id: str | int) -> list[SourceCalendar]:
        """List the calendars that are synced to a frame."""
        return SourceCalendar.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/source_calendars", cacheable=True)
        )

    async def get_source_calendar(
        self, frame_id: str | int, calendar_id: str | int
    ) -> SourceCalendar:
        """Get one synced calendar."""
        return SourceCalendar.one_from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/source_calendars/{calendar_id}")
        )

    async def update_source_calendar(
        self, frame_id: str | int, calendar_id: str | int, **fields: Any
    ) -> SourceCalendar:
        """Update a synced calendar."""
        return SourceCalendar.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/source_calendars/{calendar_id}",
                json=dict(fields),
            )
        )

    async def delete_source_calendar(self, frame_id: str | int, calendar_id: str | int) -> None:
        """Remove a synced calendar."""
        await self.request(
            "DELETE", f"{API_PREFIX}/frames/{frame_id}/source_calendars/{calendar_id}"
        )

    async def set_default_source_calendar(
        self, frame_id: str | int, calendar_id: str | int
    ) -> _JSON:
        """Set the default source calendar for new events (observed in 2.37.0; unverified)."""
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/source_calendars/set_default_for_new_events",
            json={"source_calendar_id": str(calendar_id)},
        )

    async def get_source_calendar_categorizations(self, frame_id: str | int) -> _JSON:
        """List calendar-to-profile categorizations (observed in 2.37.0; unverified)."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/source_calendar_categorizations")

    async def get_recent_invited_emails(self, frame_id: str | int) -> _JSON:
        """List recently invited calendar event emails (observed in 2.37.0; unverified)."""
        return await self._get(
            f"{API_PREFIX}/frames/{frame_id}/calendar_events/recent_invited_emails"
        )

    async def get_calendar_accounts(self, frame_id: str | int) -> _JSON:
        """List connected calendar accounts (Google, Apple, ...)."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/calendars")

    async def add_webcal(self, frame_id: str | int, url: str, **fields: Any) -> _JSON:
        """Subscribe the frame to a WebCal/iCal URL."""
        return await self.request(
            "POST", f"{API_PREFIX}/frames/{frame_id}/webcal_accounts", json={"url": url, **fields}
        )

    async def get_event_notification_settings(self, frame_id: str | int) -> _JSON:
        """Get event notification settings."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/event_notification_settings")

    async def update_event_notification_settings(self, frame_id: str | int, **fields: Any) -> _JSON:
        """Update event notification settings."""
        return await self.request(
            "PUT",
            f"{API_PREFIX}/frames/{frame_id}/event_notification_settings",
            json=fields,
        )

    # ---------------------------------------------------------------- devices

    async def get_devices(self, frame_id: str | int) -> list[Device]:
        """List the physical devices that belong to a frame."""
        return Device.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/devices", cacheable=True)
        )

    async def get_device(self, frame_id: str | int, device_id: str | int) -> Device:
        """Get one device."""
        return Device.one_from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}")
        )

    async def update_device(
        self, frame_id: str | int, device_id: str | int, **fields: Any
    ) -> Device:
        """Change settings on a physical display.

        Use this method for display settings. ``PUT /api/frames/{id}`` accepts the
        same fields and returns ``200``, but does not change them. See
        :meth:`update_frame`.

        We changed these fields on a real display: ``brightness``, ``nightlight``,
        ``nightlight_brightness``, ``sleep_sound_volume``, ``sleeps_at``,
        ``wakes_at``, ``slideshow_speed``, ``show_caption``, ``blur_effect``,
        ``side_by_side``, ``show_heart``, and ``name``.

        ``nightlight_color`` accepts only the values in
        :class:`~pyskylight.models.NightlightColor`. In our tests, ``sleep_mode``
        accepted only its current value. Other values returned a 500.

        Warning:
            The API can accept a setting that the device does not use. Only a
            Skylight Buddy uses the ``nightlight*`` and ``sleep_sound*`` fields.
            But for a calendar display, the API also returns these fields, stores
            new values, and checks that the color is valid. A ``200`` means only
            that the server stored the value. In contrast, :meth:`create_alarm`
            fails for a device that is not a Buddy. The Skylight app offers these
            settings only if ``role`` is ``"buddy"``, and does not use
            ``nightlight_color``. Check :attr:`Device.role` before you use these
            fields. See ``docs/api-notes.md``.

        Args:
            frame_id: The frame the device belongs to.
            device_id: The device to update.
            **fields: Device fields to change.
        """
        return Device.one_from_document(
            await self.request(
                "PUT",
                f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}",
                json=dict(fields),
            )
        )

    async def rename_device(self, frame_id: str | int, device_id: str | int, name: str) -> Device:
        """Rename a device."""
        return await self.update_device(frame_id, device_id, name=name)

    async def delete_device(self, frame_id: str | int, device_id: str | int) -> None:
        """Remove a device from the frame."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}")

    async def start_device_sleep(self, frame_id: str | int, device_id: str | int) -> _JSON:
        """Put a device to sleep now (Buddy control; Calendar frames ignore it)."""
        return await self.request(
            "POST", f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/start_sleep"
        )

    async def end_device_sleep(self, frame_id: str | int, device_id: str | int) -> _JSON:
        """Wake a sleeping device now (Buddy control; Calendar frames ignore it)."""
        return await self.request(
            "POST", f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/end_sleep"
        )

    async def set_device_sleeping(
        self, frame_id: str | int, device_id: str | int, sleeping: bool
    ) -> _JSON:
        """Put a device to sleep now or wake it now."""
        if sleeping:
            return await self.start_device_sleep(frame_id, device_id)
        return await self.end_device_sleep(frame_id, device_id)

    async def get_device_config(self, frame_id: str | int, device_id: str | int) -> _JSON:
        """Get device configuration (observed in Skylight Android 2.37.0; unverified)."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/device_config")

    async def update_device_config(
        self, frame_id: str | int, device_id: str | int, **fields: Any
    ) -> _JSON:
        """Update device configuration (observed in Skylight Android 2.37.0; unverified)."""
        return await self.request(
            "PATCH",
            f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/device_config",
            json=fields,
        )

    async def get_sleep_schedule_blocks(self, frame_id: str | int, device_id: str | int) -> _JSON:
        """List Buddy Ok-to-Wake sleep schedule blocks on a device (unverified)."""
        return await self._get(
            f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/sleep_schedule_blocks"
        )

    async def create_sleep_schedule_block(
        self, frame_id: str | int, device_id: str | int, **fields: Any
    ) -> _JSON:
        """Create a Buddy sleep schedule block on a device (unverified)."""
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/sleep_schedule_blocks",
            json=fields,
        )

    async def update_sleep_schedule_block(
        self,
        frame_id: str | int,
        device_id: str | int,
        block_id: str | int,
        **fields: Any,
    ) -> _JSON:
        """Update a Buddy sleep schedule block on a device (unverified)."""
        return await self.request(
            "PATCH",
            f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/sleep_schedule_blocks/{block_id}",
            json=fields,
        )

    async def delete_sleep_schedule_block(
        self, frame_id: str | int, device_id: str | int, block_id: str | int
    ) -> None:
        """Delete a Buddy sleep schedule block on a device (unverified)."""
        await self.request(
            "DELETE",
            f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/sleep_schedule_blocks/{block_id}",
        )

    async def get_alarms(self, frame_id: str | int, device_id: str | int) -> list[Alarm]:
        """List the alarms on a device."""
        return Alarm.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/alarms")
        )

    async def create_alarm(self, frame_id: str | int, device_id: str | int, **fields: Any) -> _JSON:
        """Create an alarm on a device.

        Warning:
            Only a Skylight Buddy has alarms. For a calendar display, the API
            returns ``422 Device must be a buddy device`` for any body. It checks
            the device before it checks the fields, so we could not test which
            fields it accepts. We tested this on a ``15-CAL-2.0``.
        """
        return await self.request(
            "POST", f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/alarms", json=fields
        )

    async def update_alarm(
        self,
        frame_id: str | int,
        device_id: str | int,
        alarm_id: str | int,
        **fields: Any,
    ) -> _JSON:
        """Update an alarm."""
        return await self.request(
            "PATCH",
            f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/alarms/{alarm_id}",
            json=fields,
        )

    async def delete_alarm(
        self, frame_id: str | int, device_id: str | int, alarm_id: str | int
    ) -> None:
        """Delete an alarm."""
        await self.request(
            "DELETE",
            f"{API_PREFIX}/frames/{frame_id}/devices/{device_id}/alarms/{alarm_id}",
        )

    # ---------------------------------------------------------------- rewards

    async def get_rewards(
        self,
        frame_id: str | int,
        *,
        redeemed_at_min: datetime | str | None = None,
        redeemed_at_max: datetime | str | None = None,
    ) -> list[Reward]:
        """List rewards.

        Args:
            frame_id: The frame to query.
            redeemed_at_min: Include only rewards that were redeemed at or after this time.
            redeemed_at_max: Include only rewards that were redeemed at or before this time.
        """
        return Reward.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/rewards",
                redeemed_at_min=redeemed_at_min,
                redeemed_at_max=redeemed_at_max,
            )
        )

    async def get_reward(self, frame_id: str | int, reward_id: str | int) -> Reward:
        """Get one reward."""
        return Reward.one_from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/rewards/{reward_id}")
        )

    async def create_rewards(
        self,
        frame_id: str | int,
        name: str,
        point_value: int,
        category_ids: Sequence[str | int],
        **fields: Any,
    ) -> list[Reward]:
        """Create a reward for one or more family profiles.

        Args:
            frame_id: The frame to create the reward on.
            name: Reward name.
            point_value: Number of points that the reward costs.
            category_ids: Profiles that can get the reward. If the list is missing,
                the API returns ``422 Category ids is required``.
            **fields: Any other reward fields, sent without changes.

        Returns:
            The created rewards, one for each profile.
        """
        return Reward.from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/rewards",
                json=_body(
                    name=name,
                    point_value=point_value,
                    category_ids=[str(c) for c in category_ids],
                    **fields,
                ),
            )
        )

    async def update_reward(
        self, frame_id: str | int, reward_id: str | int, **fields: Any
    ) -> _JSON:
        """Update a reward."""
        return await self.request(
            "PATCH", f"{API_PREFIX}/frames/{frame_id}/rewards/{reward_id}", json=fields
        )

    async def delete_reward(self, frame_id: str | int, reward_id: str | int) -> None:
        """Delete a reward."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/rewards/{reward_id}")

    async def redeem_reward(
        self, frame_id: str | int, reward_id: str | int, **fields: Any
    ) -> _JSON:
        """Redeem a reward."""
        return await self.request(
            "POST", f"{API_PREFIX}/frames/{frame_id}/rewards/{reward_id}/redeem", json=fields
        )

    async def unredeem_reward(
        self, frame_id: str | int, reward_id: str | int, **fields: Any
    ) -> _JSON:
        """Undo the redemption of a reward."""
        return await self.request(
            "POST", f"{API_PREFIX}/frames/{frame_id}/rewards/{reward_id}/unredeem", json=fields
        )

    async def get_reward_points(self, frame_id: str | int) -> list[RewardPoint]:
        """Get the reward point balance of each profile.

        This endpoint returns a plain JSON array, not a JSON:API document.
        """
        return RewardPoint.from_response(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/reward_points")
        )

    async def update_reward_points(
        self, frame_id: str | int, category_ids: Sequence[str | int], points: int, **fields: Any
    ) -> _JSON:
        """Add or subtract reward points for one or more profiles.

        Args:
            frame_id: The frame to update.
            category_ids: Profiles to update. If the list is missing, the API
                returns ``422 Category ids is required``.
            points: Points to add. To subtract points, use a negative number.
            **fields: Any other fields, sent without changes.
        """
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/reward_points",
            json=_body(category_ids=[str(c) for c in category_ids], points=points, **fields),
        )

    # ----------------------------------------------------------------- nudges

    async def get_nudges(
        self, frame_id: str | int, after: date | str, before: date | str
    ) -> list[Nudge]:
        """List nudges (Messages) in a date range.

        Args:
            frame_id: The frame to query.
            after: First date/timestamp to include.
            before: End of the range.

        If ``after`` or ``before`` is missing, the API returns
        ``422 After/Before is required``.
        """
        return Nudge.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/nudges",
                headers=_NUDGE_HEADERS,
                after=after,
                before=before,
            )
        )

    async def get_nudge_deliveries(
        self, frame_id: str | int, after: date | str, before: date | str
    ) -> list[NudgeDelivery]:
        """List the nudge (Messages) delivery ledger in a date range.

        Each entry records a message that actually rendered on a frame.
        """
        return NudgeDelivery.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/nudge_deliveries",
                headers=_NUDGE_HEADERS,
                after=after,
                before=before,
            )
        )

    async def create_nudge(
        self,
        frame_id: str | int,
        body: str,
        deliver_at: datetime | str,
        category_ids: Sequence[str | int] | None = None,
        *,
        all_profiles: bool | None = None,
        all_devices: bool = True,
        device_ids: Sequence[str | int] | None = None,
        sender_category_id: str | int | None = None,
        rrule: str | None = None,
        recurring_until: date | str | None = None,
        voice_kind: str = VoiceKind.KIRK,
        **fields: Any,
    ) -> Nudge:
        """Create a nudge (Message) that renders full-screen on a frame.

        Args:
            frame_id: The frame to create the nudge on.
            body: The text to display and optionally read aloud.
            deliver_at: When to deliver the nudge. Must be timezone-aware
                (naive timestamps are stored as UTC by the server and refused
                locally).
            category_ids: Family profile ids to address the message to. Sent as
                integers on the wire. Omit when ``all_profiles=True``.
            all_profiles: Whether to address everyone. Defaults to ``True`` when
                ``category_ids`` is ``None`` and ``False`` otherwise.
            all_devices: Whether to render on every device attached to the frame.
            device_ids: Specific device ids to render on when
                ``all_devices=False``. Sent as strings on the wire (numeric
                device ids are silently dropped by Skylight).
            sender_category_id: Optional "From" family profile id.
            rrule: Optional RRULE string, for example ``"FREQ=DAILY"``.
            recurring_until: Optional end date for a recurring nudge.
            voice_kind: Read-aloud mode: ``"kirk_voice"``, ``"parent_voice"``,
                or ``"silent"``. See :class:`~pyskylight.models.VoiceKind`.
            **fields: Any other nudge fields, sent without changes.
        """
        if not isinstance(body, str) or not body.strip():
            raise ValueError("body must not be blank")
        resolved_all_profiles = (
            category_ids is None
            if all_profiles is None
            else _nudge_bool(all_profiles, "all_profiles")
        )
        resolved_all_devices = _nudge_bool(all_devices, "all_devices")

        payload: dict[str, Any] = {
            "body": body,
            "all_profiles": resolved_all_profiles,
            "all_devices": resolved_all_devices,
            "sender_category_id": (
                None
                if sender_category_id is None
                else _nudge_category_id(sender_category_id, "sender_category_id")
            ),
            "deliver_at": _nudge_deliver_at(deliver_at),
            "rrule": _nudge_rrule(rrule),
            "voice_kind": _nudge_voice_kind(voice_kind),
            **fields,
        }
        if resolved_all_profiles:
            if category_ids is not None:
                raise ValueError("do not pass category_ids when all_profiles=True")
        else:
            if category_ids is None:
                raise ValueError("category_ids is required when all_profiles=False")
            recipients = _nudge_category_ids(category_ids)
            if not recipients:
                raise ValueError("category_ids must not be empty when all_profiles=False")
            payload["category_ids"] = recipients

        if resolved_all_devices:
            if device_ids is not None:
                raise ValueError("do not pass device_ids when all_devices=True")
        else:
            if device_ids is None:
                raise ValueError("device_ids is required when all_devices=False")
            screens = _nudge_device_ids(device_ids)
            if not screens:
                raise ValueError("device_ids must not be empty when all_devices=False")
            payload["device_ids"] = screens

        if recurring_until is not None:
            payload["recurring_until"] = _fmt(recurring_until)

        return Nudge.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/nudges",
                json=payload,
                headers=_NUDGE_HEADERS,
            )
        )

    async def update_nudge(self, frame_id: str | int, nudge_id: str | int, **fields: Any) -> Nudge:
        """Update a nudge. Explicit ``None`` values are sent (e.g. to clear ``rrule``)."""
        payload = dict(fields)
        if "body" in payload:
            body_val = payload["body"]
            if not isinstance(body_val, str) or not body_val.strip():
                raise ValueError("body must not be blank")
        if "deliver_at" in payload:
            payload["deliver_at"] = _nudge_deliver_at(payload["deliver_at"])
        if "all_profiles" in payload:
            payload["all_profiles"] = _nudge_bool(payload["all_profiles"], "all_profiles")
        if "all_devices" in payload:
            payload["all_devices"] = _nudge_bool(payload["all_devices"], "all_devices")
        if "category_ids" in payload:
            if payload.get("all_profiles") is True:
                raise ValueError("do not pass category_ids when all_profiles=True")
            recipients = _nudge_category_ids(payload["category_ids"])
            if not recipients:
                raise ValueError("category_ids must not be empty")
            payload["category_ids"] = recipients
        if "device_ids" in payload:
            if payload.get("all_devices") is True:
                raise ValueError("do not pass device_ids when all_devices=True")
            screens = _nudge_device_ids(payload["device_ids"])
            if not screens:
                raise ValueError("device_ids must not be empty")
            payload["device_ids"] = screens
        if "sender_category_id" in payload and payload["sender_category_id"] is not None:
            payload["sender_category_id"] = _nudge_category_id(
                payload["sender_category_id"], "sender_category_id"
            )
        if "rrule" in payload:
            payload["rrule"] = _nudge_rrule(payload["rrule"])
        if "voice_kind" in payload:
            payload["voice_kind"] = _nudge_voice_kind(payload["voice_kind"])
        if "recurring_until" in payload and payload["recurring_until"] is not None:
            payload["recurring_until"] = _fmt(payload["recurring_until"])
        return Nudge.one_from_document(
            await self.request(
                "PATCH",
                f"{API_PREFIX}/frames/{frame_id}/nudges/{nudge_id}",
                json=payload,
                headers=_NUDGE_HEADERS,
            )
        )

    async def delete_nudge(self, frame_id: str | int, nudge_id: str | int) -> None:
        """Delete a nudge (and all future occurrences of a recurring series)."""
        await self.request(
            "DELETE",
            f"{API_PREFIX}/frames/{frame_id}/nudges/{nudge_id}",
            headers=_NUDGE_HEADERS,
        )

    async def get_nudge_notification_settings(self, frame_id: str | int) -> _JSON:
        """Get notification settings for nudges (Messages).

        Note:
            Observed in Skylight Android 2.37.0; response schema not yet live-verified.
        """
        return await self._get(
            f"{API_PREFIX}/frames/{frame_id}/nudge_notification_settings",
            headers=_NUDGE_HEADERS,
        )

    async def update_nudge_notification_settings(self, frame_id: str | int, **fields: Any) -> _JSON:
        """Update notification settings for nudges (Messages).

        Note:
            Observed in Skylight Android 2.37.0; ``PATCH`` verb matches
            ``task_notification_settings`` and is not yet live-verified.
        """
        return await self.request(
            "PATCH",
            f"{API_PREFIX}/frames/{frame_id}/nudge_notification_settings",
            json=fields,
            headers=_NUDGE_HEADERS,
        )

    # ------------------------------------------------------ photos & messages

    async def get_messages_page(
        self,
        frame_id: str | int,
        *,
        page_token: str | None = None,
        **params: Any,
    ) -> MessagePage:
        """Get one page of photos/videos on a frame, including ``next_page_token``.

        Args:
            frame_id: The frame to query.
            page_token: Optional pagination token (for example ``"MESSAGES_START"``
                or :attr:`~pyskylight.models.MessagePage.next_page_token` from a
                previous page).
            **params: Additional query parameters such as ``page``.
        """
        payload = await self.request(
            "GET",
            f"{API_PREFIX}/frames/{frame_id}/messages",
            params=_params(page_token=page_token, **params),
        )
        doc = Document(payload)
        meta = doc.meta
        raw_next = meta.get("next_page_token")
        next_token = raw_next.strip() if isinstance(raw_next, str) and raw_next.strip() else None
        raw_current = meta.get("current_page")
        current_page = (
            raw_current
            if isinstance(raw_current, int) and not isinstance(raw_current, bool)
            else None
        )
        raw_num = meta.get("num_pages")
        num_pages = raw_num if isinstance(raw_num, int) and not isinstance(raw_num, bool) else None
        return MessagePage(
            messages=[Message.from_resource(r) for r in doc.data_list],
            next_page_token=next_token,
            current_page=current_page,
            num_pages=num_pages,
        )

    async def get_messages(
        self,
        frame_id: str | int,
        *,
        page_token: str | None = None,
        **params: Any,
    ) -> list[Message]:
        """List the photos on the frame, with the newest first.

        Args:
            frame_id: The frame to query.
            page_token: Optional pagination token (for example ``"MESSAGES_START"``
                or ``meta.next_page_token`` from a previous page).
            **params: Additional query parameters such as ``page``.
        """
        page = await self.get_messages_page(frame_id, page_token=page_token, **params)
        return page.messages

    async def iter_messages(
        self,
        frame_id: str | int,
        *,
        page_token: str | None = None,
        max_pages: int | None = None,
    ) -> AsyncIterator[Message]:
        """Iterate through photos/videos on a frame across pages using ``next_page_token``.

        Args:
            frame_id: The frame to query.
            page_token: Optional starting pagination token.
            max_pages: Optional maximum number of pages to fetch (must be >= 1).
        """
        if max_pages is not None and (
            not isinstance(max_pages, int) or isinstance(max_pages, bool) or max_pages < 1
        ):
            raise ValueError(f"max_pages must be a positive integer, got {max_pages!r}")
        token = page_token
        seen_tokens: set[str] = set()
        pages_fetched = 0
        while True:
            page = await self.get_messages_page(frame_id, page_token=token)
            pages_fetched += 1
            for message in page.messages:
                yield message
            if max_pages is not None and pages_fetched >= max_pages:
                return
            next_token = page.next_page_token
            if next_token is None or next_token == token or next_token in seen_tokens:
                return
            if token is not None:
                seen_tokens.add(token)
            token = next_token

    async def get_message_ids(self, frame_id: str | int) -> _JSON:
        """List all photo/message ids on a frame (observed in 2.37.0; unverified)."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/messages/all_ids")

    async def get_message(self, frame_id: str | int, message_id: str | int) -> Message:
        """Get one message."""
        return Message.one_from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}")
        )

    async def update_message_caption(
        self, frame_id: str | int, message_id: str | int, caption: str
    ) -> _JSON:
        """Update a photo caption."""
        return await self.request(
            "PUT",
            f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}/caption",
            json={"caption": caption},
        )

    async def delete_message(self, frame_id: str | int, message_id: str | int) -> None:
        """Delete a message."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}")

    async def delete_messages(self, frame_id: str | int, message_ids: Sequence[str | int]) -> None:
        """Delete multiple photos/messages at once (observed in 2.37.0; unverified)."""
        ids = _validate_id_list(message_ids, "message_ids")
        await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/messages/destroy_multiple",
            json={"ids": ids},
        )

    async def copy_message_to_frames(
        self, frame_id: str | int, message_id: str | int, frame_ids: Sequence[str | int]
    ) -> _JSON:
        """Copy a photo/message to other frames (observed in 2.37.0; unverified)."""
        frames = _validate_frame_ids(frame_ids)
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}/copy_to_frames",
            json={"frame_ids": frames},
        )

    async def get_message_comments(self, frame_id: str | int, message_id: str | int) -> _JSON:
        """List comments on a photo/message (observed in 2.37.0; unverified)."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}/comments")

    async def create_message_comment(
        self, frame_id: str | int, message_id: str | int, body: str, **fields: Any
    ) -> _JSON:
        """Add a comment to a photo/message (observed in 2.37.0; unverified)."""
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}/comments",
            json=_body(body=body, **fields),
        )

    async def delete_message_comment(
        self, frame_id: str | int, message_id: str | int, comment_id: str | int
    ) -> None:
        """Delete a comment on a photo/message (observed in 2.37.0; unverified)."""
        await self.request(
            "DELETE",
            f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}/comments/{comment_id}",
        )

    async def get_message_likes(self, frame_id: str | int, message_id: str | int) -> _JSON:
        """List likes on a photo/message (observed in 2.37.0; unverified)."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/messages/{message_id}/likes")

    async def get_albums(self, frame_id: str | int) -> _JSON:
        """List albums."""
        return await self._get(f"{API_PREFIX}/frames/{frame_id}/albums")

    async def create_album(self, frame_id: str | int, title: str, **fields: Any) -> _JSON:
        """Create an album.

        Args:
            frame_id: The frame to create the album on.
            title: Album title. The field is ``title``, not ``name``.
            **fields: Any other album fields, sent without changes.
        """
        return await self.request(
            "POST", f"{API_PREFIX}/frames/{frame_id}/albums", json=_body(title=title, **fields)
        )

    async def update_album(self, frame_id: str | int, album_id: str | int, **fields: Any) -> _JSON:
        """Update an album (observed in 2.37.0; unverified)."""
        return await self.request(
            "PATCH", f"{API_PREFIX}/frames/{frame_id}/albums/{album_id}", json=fields
        )

    async def add_messages_to_album(
        self, frame_id: str | int, album_id: str | int, message_ids: Sequence[str | int]
    ) -> _JSON:
        """Add photos/messages to an album (observed in 2.37.0; unverified)."""
        ids = _validate_id_list(message_ids, "message_ids")
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/albums/add_to",
            json={"album_id": str(album_id), "message_ids": ids},
        )

    async def remove_messages_from_album(
        self, frame_id: str | int, album_id: str | int, message_ids: Sequence[str | int]
    ) -> _JSON:
        """Remove photos/messages from an album (observed in 2.37.0; unverified)."""
        ids = _validate_id_list(message_ids, "message_ids")
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/albums/remove_from",
            json={"album_id": str(album_id), "message_ids": ids},
        )

    async def delete_album(self, frame_id: str | int, album_id: str | int) -> None:
        """Delete an album."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/albums/{album_id}")

    async def get_cloud_upload_credentials(self) -> _JSON:
        """Fetch short-lived AWS S3 credentials for uploading photos or videos."""
        return await self._get(f"{API_PREFIX}/messages/cloud_upload_credentials")

    async def notify_media_upload(
        self,
        frame_ids: Sequence[str | int],
        bucket: str,
        key: str,
        etag: str,
        ext: str,
        *,
        caption: str = "",
    ) -> _JSON:
        """Register a completed S3 upload with Skylight.

        Args:
            frame_ids: Frames to deliver the uploaded photo or video to.
            bucket: S3 bucket name returned by :meth:`get_cloud_upload_credentials`.
            key: S3 object key that was uploaded.
            etag: ETag returned by S3 (quoted or unquoted).
            ext: Lowercase file extension, for example ``"jpg"`` or ``"mp4"``.
            caption: Optional photo caption.
        """
        frames = _validate_frame_ids(frame_ids)
        norm_ext = ext.lstrip(".").lower()
        if not _EXT_RE.fullmatch(norm_ext):
            raise ValueError(f"invalid media file extension: {ext!r}")
        clean_etag = _normalize_etag(etag)
        body = {
            "file_upload": {"bucket": bucket, "etag": f'"{clean_etag}"', "key": key},
            "frame_ids": frames,
            "caption": caption,
            "ext": norm_ext,
        }
        return await self.request("POST", f"{API_PREFIX}/messages/uploads", json=body)

    async def upload_media(
        self,
        frame_ids: Sequence[str | int],
        file_data: bytes,
        ext: str,
        content_type: str,
        *,
        caption: str = "",
        upload_timeout: float = UPLOAD_TIMEOUT,
    ) -> _JSON:
        """Upload a photo or video end-to-end: fetch S3 creds, SigV4 PUT, notify Skylight.

        Args:
            frame_ids: One or more frame ids to receive the upload.
            file_data: Raw file bytes.
            ext: File extension, for example ``"jpg"``, ``"png"``, or ``"mp4"``.
            content_type: MIME type, for example ``"image/jpeg"``.
            caption: Optional photo caption.
            upload_timeout: Time limit for the S3 PUT request, in seconds.
        """
        frames = _validate_frame_ids(frame_ids)
        if not isinstance(file_data, bytes) or not file_data:
            raise ValueError("file_data must be non-empty bytes")
        norm_ext = ext.lstrip(".").lower()
        if not _EXT_RE.fullmatch(norm_ext):
            raise ValueError(f"invalid media file extension: {ext!r}")
        if not isinstance(content_type, str) or not content_type.strip():
            raise ValueError("content_type must not be blank")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in content_type):
            raise ValueError("content_type must not contain control characters")
        clean_content_type = re.sub(r" +", " ", content_type.strip())

        creds_resp = await self.get_cloud_upload_credentials()
        try:
            data = creds_resp["data"]
            creds = data["credentials"]
            bucket = data["bucket"]
            region = data["region"]
            raw_prefix = data["key_prefix"]
            if not isinstance(raw_prefix, str):
                raise TypeError("key_prefix must be a string")
            prefix = raw_prefix.rstrip("/")
            access_key = creds["access_key_id"]
            secret_key = creds["secret_access_key"]
            session_token = creds["session_token"]
            if not all(
                isinstance(v, str)
                and v.strip()
                and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in v)
                for v in (bucket, region, prefix, access_key, secret_key, session_token)
            ):
                raise TypeError("credential fields must be non-empty safe strings")
            key = f"{prefix}/{uuid.uuid4()}.{norm_ext}"
            s3_url = build_s3_put_url(bucket, region, key)
        except (KeyError, TypeError, AttributeError, ValueError) as err:
            raise ApiError(
                200,
                f"cloud_upload_credentials returned malformed data: {err}",
                url=f"{self._base_url}{API_PREFIX}/messages/cloud_upload_credentials",
            ) from err

        put_headers = await asyncio.to_thread(
            sigv4_sign,
            "PUT",
            s3_url,
            {"Content-Type": clean_content_type},
            file_data,
            access_key,
            secret_key,
            session_token,
            region=region,
        )
        put_headers["Content-Length"] = str(len(file_data))

        try:
            async with self._get_session().put(
                s3_url,
                data=file_data,
                headers=put_headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=upload_timeout),
            ) as resp:
                if resp.status not in (200, 204):
                    text = await resp.text(errors="replace")
                    raise ApiError(
                        resp.status,
                        f"S3 upload failed: {text[:200] or resp.reason or 'unknown error'}",
                        url=s3_url,
                    )
                raw_etag = resp.headers.get("ETag")
                try:
                    etag = _normalize_etag(raw_etag)
                except ValueError as err:
                    raise ApiError(resp.status, f"S3 upload response {err}", url=s3_url) from err
        except (TimeoutError, aiohttp.ClientError) as err:
            detail = str(err) or type(err).__name__
            raise SkylightError(f"S3 upload failed: {detail}") from err

        return await self.notify_media_upload(
            frames,
            bucket=bucket,
            key=key,
            etag=etag,
            ext=norm_ext,
            caption=caption,
        )

    # ------------------------------------------------------------------ meals

    async def get_meal_categories(self, frame_id: str | int) -> list[MealCategory]:
        """List the meal planner categories: Breakfast, Lunch, Dinner, Snack."""
        return MealCategory.from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/meals/categories")
        )

    async def update_meal_category(
        self, frame_id: str | int, category_id: str | int, **fields: Any
    ) -> MealCategory:
        """Update a meal category (for example, ``enabled=False``)."""
        return MealCategory.one_from_document(
            await self.request(
                "PATCH",
                f"{API_PREFIX}/frames/{frame_id}/meals/categories/{category_id}",
                json=fields,
            )
        )

    async def get_meal_recipes(self, frame_id: str | int) -> list[Recipe]:
        """List the recipes, including the meal category of each one."""
        return Recipe.from_document(
            await self._get(
                f"{API_PREFIX}/frames/{frame_id}/meals/recipes", include="meal_category"
            )
        )

    async def get_meal_recipe(self, frame_id: str | int, recipe_id: str | int) -> Recipe:
        """Get one recipe."""
        return Recipe.one_from_document(
            await self._get(f"{API_PREFIX}/frames/{frame_id}/meals/recipes/{recipe_id}")
        )

    async def create_meal_recipe(
        self, frame_id: str | int, summary: str, meal_category_id: str | int, **fields: Any
    ) -> Recipe:
        """Create a recipe.

        Args:
            frame_id: The frame to create the recipe on.
            summary: The name of the recipe. The API has no ``title`` field.
            meal_category_id: The meal category of the recipe. If it is missing,
                the API returns a ``422`` that does not name the field.
            **fields: Any other recipe fields. The most important one is
                ``description``, the text that contains the ingredients and the
                instructions.
        """
        return Recipe.one_from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/meals/recipes",
                params=_params(include="meal_category"),
                json=_body(summary=summary, meal_category_id=str(meal_category_id), **fields),
            )
        )

    async def update_meal_recipe(
        self, frame_id: str | int, recipe_id: str | int, **fields: Any
    ) -> Recipe:
        """Update a recipe (``summary``, ``description``, ``meal_category_id``)."""
        payload = dict(fields)
        if "meal_category_id" in payload and payload["meal_category_id"] is not None:
            payload["meal_category_id"] = str(payload["meal_category_id"])
        return Recipe.one_from_document(
            await self.request(
                "PATCH",
                f"{API_PREFIX}/frames/{frame_id}/meals/recipes/{recipe_id}",
                json=payload,
            )
        )

    async def delete_meal_recipe(self, frame_id: str | int, recipe_id: str | int) -> None:
        """Delete a recipe."""
        await self.request("DELETE", f"{API_PREFIX}/frames/{frame_id}/meals/recipes/{recipe_id}")

    async def add_recipe_to_grocery_list(self, frame_id: str | int, recipe_id: str | int) -> _JSON:
        """Add the ingredients of a recipe to the default grocery list of the frame.

        Returns:
            The recipe. ``meta.auto_creation_intent_id`` is the id of the task
            that adds the ingredients.

        Note:
            The items are added **after** the response. The Skylight server finds
            the ingredients in the text of ``description``. The items are on the
            list after about ten seconds. If you read the list immediately, you
            will not see them.

        Warning:
            You cannot choose the list. The ingredients always go to the list that
            has :attr:`~pyskylight.models.SkylightList.default_grocery_list` set.
            We tested this on a frame with two shopping lists, and the second list
            stayed empty.
        """
        return await self.request(
            "POST",
            f"{API_PREFIX}/frames/{frame_id}/meals/recipes/{recipe_id}/add_to_grocery_list",
            json={},
        )

    async def get_meal_sittings(
        self,
        frame_id: str | int,
        date_min: date | str,
        date_max: date | str,
        *,
        include: Sequence[str] | str | None = "meal_category,meal_recipe",
    ) -> _JSON:
        """Get the planned meals in a date range.

        Args:
            frame_id: The frame to query.
            date_min: Start of the range. If it is missing, the API returns
                ``422 Date min is required``.
            date_max: End of the range.
            include: Related resources to include, defaulting to
                ``"meal_category,meal_recipe"``.
        """
        return await self._get(
            f"{API_PREFIX}/frames/{frame_id}/meals/sittings",
            date_min=date_min,
            date_max=date_max,
            include=include,
        )

    async def create_meal_sitting(
        self,
        frame_id: str | int,
        sitting_date: date | str,
        meal_category_id: str | int,
        meal_recipe_id: str | int,
        **fields: Any,
    ) -> list[MealSitting]:
        """Schedule a recipe into a meal slot on a date.

        The API returns a JSON:API document whose ``data`` is a one-element
        array, so this method returns ``list[MealSitting]``.
        """
        if "date" in fields:
            raise ValueError("pass sitting_date instead of date")
        payload = _body(
            date=_fmt_date(sitting_date),
            meal_category_id=str(meal_category_id),
            meal_recipe_id=str(meal_recipe_id),
            **fields,
        )
        return MealSitting.from_document(
            await self.request(
                "POST",
                f"{API_PREFIX}/frames/{frame_id}/meals/sittings",
                json=payload,
            )
        )

    async def update_meal_sitting(
        self,
        frame_id: str | int,
        sitting_id: str | int,
        instance_date: date | str,
        **fields: Any,
    ) -> _JSON:
        """Update a planned meal sitting instance on a specific date.

        Defaults ``date`` in the PUT body to ``instance_date`` unless another
        ``date`` is passed in ``**fields``.
        """
        date_str = _fmt_date(instance_date)
        payload = dict(fields)
        if "date" in payload and payload["date"] is not None:
            payload["date"] = _fmt_date(payload["date"])
        else:
            payload.setdefault("date", date_str)
        if "meal_category_id" in payload and payload["meal_category_id"] is not None:
            payload["meal_category_id"] = str(payload["meal_category_id"])
        if "meal_recipe_id" in payload and payload["meal_recipe_id"] is not None:
            payload["meal_recipe_id"] = str(payload["meal_recipe_id"])
        base = f"{API_PREFIX}/frames/{frame_id}/meals/sittings/{sitting_id}"
        return await self.request("PUT", f"{base}/instances/{date_str}", json=payload)

    async def delete_meal_sitting(
        self,
        frame_id: str | int,
        sitting_id: str | int,
        instance_date: date | str,
    ) -> None:
        """Delete a planned meal sitting instance on a specific date."""
        date_str = _fmt_date(instance_date)
        base = f"{API_PREFIX}/frames/{frame_id}/meals/sittings/{sitting_id}"
        await self.request("DELETE", f"{base}/instances/{date_str}")

    # -------------------------------------------------------------- utilities

    async def get_activities(self) -> _JSON:
        """Get the activity feed."""
        return await self._get(f"{API_PREFIX}/activities")

    async def get_colors(self) -> _JSON:
        """Get the colors that you can use for profiles and lists."""
        return await self._get(f"{API_PREFIX}/colors", cacheable=True)

    async def get_avatars(self) -> _JSON:
        """Get the available profile avatars."""
        return await self._get(f"{API_PREFIX}/avatars", cacheable=True)


class _Retry:
    """Special value that tells :meth:`Skylight.request` to get a new token and retry."""

    __slots__ = ()


_RETRY = _Retry()


def _flatten_errors(errors: Any) -> list[str]:
    """Convert the ``errors`` value of a response to a list of strings.

    The API uses two formats. If the error is about the whole request, the value
    is a list::

        {"errors": ["only repeating chores can be skipped"]}

    If the error is about specific fields, the value is an object. For example,
    the chore completions endpoint returns this::

        {"errors": {"instance_date": ["must be blank"]}}

    In the second format, the message has no meaning without the field name. For
    this reason, this function puts the field name before the message.
    """
    if isinstance(errors, dict):
        return [
            f"{field} {message}" if isinstance(message, str) else f"{field} {message!r}"
            for field, messages in errors.items()
            for message in (messages if isinstance(messages, list) else [messages])
        ]
    if isinstance(errors, list):
        out = []
        for error in errors:
            if isinstance(error, str):
                out.append(error)
            elif isinstance(error, dict):
                out.append(str(error.get("detail") or error.get("title") or error))
            else:
                out.append(str(error))
        return out
    return []


def _error_message(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    if messages := _flatten_errors(body.get("errors")):
        return "; ".join(messages)
    for key in ("error_description", "error", "message"):
        if isinstance(value := body.get(key), str):
            return value
    return None
