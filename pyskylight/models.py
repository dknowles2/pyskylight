"""Data models for Skylight API resources.

The fields come from real API responses. We compared them with the unofficial
OpenAPI spec. The API can send attributes that are not in these models. For this
reason, each model also keeps the original resource. To read an attribute that
has no field, use :attr:`~pyskylight.jsonapi.ApiObject.attributes`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .jsonapi import ApiObject, alias, relationship, relationships

__all__ = [
    "Alarm",
    "ApplyTo",
    "CalendarEvent",
    "Category",
    "Chore",
    "ChoreGroups",
    "ChoreStatus",
    "Device",
    "Frame",
    "ListItem",
    "ListItemStatus",
    "ListKind",
    "MealCategory",
    "MealSitting",
    "Message",
    "MessagePage",
    "NightlightColor",
    "Nudge",
    "NudgeDelivery",
    "Recipe",
    "Reward",
    "RewardPoint",
    "SkylightList",
    "SleepMode",
    "SourceCalendar",
    "TaskBoxItem",
    "Token",
    "User",
    "VoiceKind",
]


class ChoreStatus:
    """Values that the chore completions endpoint accepts.

    The API accepts ``"complete"``. It rejects ``"completed"`` and ``"skipped"``.
    When you get a chore, its :attr:`Chore.status` is ``"pending"``.
    """

    COMPLETE = "complete"
    PENDING = "pending"


class ListItemStatus:
    """Known values for :attr:`ListItem.status`."""

    PENDING = "pending"
    COMPLETED = "completed"


class ListKind:
    """Known values for :attr:`SkylightList.kind`."""

    SHOPPING = "shopping"
    TODO = "to_do"


class NightlightColor:
    """Values that the API accepts for ``nightlight_color`` on a device.

    We tested these on a real display. The API rejects ``white``, ``warm``, and
    ``purple`` with ``422 Nightlight color is not included in the list``.
    """

    OFF = "off"
    RED = "red"
    ORANGE = "orange"
    YELLOW = "yellow"
    GREEN = "green"
    BLUE = "blue"
    PINK = "pink"

    ALL = (OFF, RED, ORANGE, YELLOW, GREEN, BLUE, PINK)


class ApplyTo:
    """Which occurrences of a recurring chore to update or delete."""

    THIS = "this"
    THIS_AND_FUTURE = "this_and_future"
    ALL = "all"


class SleepMode:
    """Known values for ``sleep_mode`` on a device."""

    SCREEN_OFF = "screen_off"
    DIM_CLOCK = "dim_clock"

    ALL = (SCREEN_OFF, DIM_CLOCK)


class VoiceKind:
    """Read-aloud modes that the nudges (Messages) API accepts.

    ``silent`` shows the message on screen without audio. ``None`` or any other
    value returns HTTP 500 from Skylight.
    """

    KIRK = "kirk_voice"
    PARENT = "parent_voice"
    SILENT = "silent"

    ALL = (KIRK, PARENT, SILENT)


@dataclass(frozen=True, kw_only=True)
class Category(ApiObject):
    """A family member profile.

    The API calls these "categories". The Skylight app calls them "profiles".
    """

    category_id: int | None = field(default=None, metadata=alias("id"))
    label: str | None = None
    color: str | None = None
    selected_for_chore_chart: bool | None = None
    linked_to_profile: bool | None = None
    profile_picture_urls: dict[str, Any] = field(default_factory=dict)
    avatar_id: str | None = field(default=None, metadata=relationship("avatar"))
    family_member_id: str | None = field(default=None, metadata=relationship("family_member"))
    source_calendar_ids: list[str] = field(
        default_factory=list, metadata=relationships("source_calendars")
    )

    @property
    def profile_picture_url(self) -> str | None:
        """The largest available profile picture, or ``None`` if there is no picture."""
        urls = self.profile_picture_urls
        for key in ("original", "xl", "large", "medium", "small"):
            if isinstance(value := urls.get(key), str) and value:
                return value
        return None


@dataclass(frozen=True, kw_only=True)
class Chore(ApiObject):
    """One occurrence of a chore (task).

    The API returns a recurring chore once for each occurrence. :attr:`id`
    identifies the occurrence and has the form ``"<chore_id>-<date>"``.
    :attr:`chore_id` identifies the chore. Use :attr:`chore_id` to update, delete,
    or complete the chore.

    A chore that is up for grabs (:attr:`up_for_grabs`) has no
    :attr:`category_id`. It belongs to nobody until somebody claims it. The
    Skylight app shows these chores under "Up for Grabs". Pass
    ``include_up_for_grabs=True`` to :meth:`~pyskylight.client.Skylight.get_chores`
    or call :meth:`~pyskylight.client.Skylight.get_all_chores` to retrieve them.
    To complete one, you must give the profile that did the chore.
    """

    chore_id: str | None = field(default=None, metadata=alias("group"))
    series: str | None = None
    summary: str | None = None
    description: str | None = None
    status: str | None = None
    start: date | None = None
    start_time: str | None = None
    completed_on: date | None = None
    completed_at: datetime | None = None
    is_future: bool | None = None
    recurring: bool | None = None
    recurring_until: str | None = None
    recurrence_set: list[str] = field(default_factory=list)
    renewal_interval: int | None = None
    renewal_unit: str | None = None
    reward_points: int | None = None
    emoji_icon: str | None = None
    routine: bool | None = None
    position: int | None = None
    origin: str | None = None
    up_for_grabs: bool | None = None
    timer_seconds: int | None = None
    category_id: str | None = field(default=None, metadata=relationship("category"))
    completed_category_id: str | None = field(
        default=None, metadata=relationship("completed_category")
    )

    @property
    def unassigned(self) -> bool:
        """True if this chore is up for grabs and belongs to no profile."""
        return bool(self.up_for_grabs) and self.category_id is None

    @property
    def completed(self) -> bool:
        """True if this occurrence is complete."""
        return (
            self.completed_on is not None
            or self.completed_at is not None
            or self.status in (ChoreStatus.COMPLETE, "completed")
        )


@dataclass(frozen=True, kw_only=True)
class ChoreGroups:
    """The response from ``GET /api/frames/{id}/chores/all``, in groups.

    Attributes:
        chores: Chores in groups. The keys are ``late``, ``today``,
            ``today_timed``, ``any_day``, and ``future``.
        routines: Routine chores, in the same groups.
        raw: The original response body.
    """

    chores: dict[str, list[Chore]] = field(default_factory=dict)
    routines: dict[str, list[Chore]] = field(default_factory=dict)
    raw: dict[str, Any] = field(repr=False, compare=False, default_factory=dict)

    @classmethod
    def from_response(cls, payload: Any) -> ChoreGroups:
        """Create the groups from the original response body."""
        body: dict[str, Any] = payload if isinstance(payload, dict) else {}
        return cls(
            chores=cls._buckets(body.get("chores")),
            routines=cls._buckets(body.get("routines")),
            raw=body,
        )

    @staticmethod
    def _buckets(value: Any) -> dict[str, list[Chore]]:
        if not isinstance(value, dict):
            return {}
        return {name: Chore.from_document(bucket) for name, bucket in value.items()}

    @property
    def all(self) -> list[Chore]:
        """All chores from all groups, including routines."""
        return [
            chore
            for group in (self.chores, self.routines)
            for bucket in group.values()
            for chore in bucket
        ]


@dataclass(frozen=True, kw_only=True)
class TaskBoxItem(ApiObject):
    """A task with no date, in the task box (inbox) of the frame."""

    item_id: int | None = field(default=None, metadata=alias("id"))
    summary: str | None = None
    emoji_icon: str | None = None
    routine: bool | None = None
    reward_points: int | None = None


@dataclass(frozen=True, kw_only=True)
class ListItem(ApiObject):
    """An entry on a grocery or to-do list."""

    label: str | None = None
    status: str | None = None
    section: str | None = None
    position: int | None = None
    created_at: datetime | None = None

    @property
    def completed(self) -> bool:
        """True if the item is checked."""
        return self.status == ListItemStatus.COMPLETED


@dataclass(frozen=True, kw_only=True)
class SkylightList(ApiObject):
    """A grocery or to-do list.

    The name is ``SkylightList``, not ``List``, so that you do not confuse it
    with :class:`typing.List`.
    """

    label: str | None = None
    color: str | None = None
    kind: str | None = None
    default_grocery_list: bool | None = None
    draft: bool | None = None
    hide_on_device: bool | None = None
    list_item_ids: list[str] = field(default_factory=list, metadata=relationships("list_items"))
    items: list[ListItem] = field(default_factory=list, compare=False)
    sections: list[dict[str, Any]] = field(default_factory=list, compare=False)


@dataclass(frozen=True, kw_only=True)
class Message(ApiObject):
    """A photo sent to the frame.

    Skylight calls photos "messages". In all the messages that we saw,
    ``asset_type`` was ``"photo"``. Frames also support video, so there are
    probably other values that we do not know.

    The URLs expire. Do not store them. To get new URLs, read the message again.
    """

    caption: str | None = None
    asset_type: str | None = None
    asset_url: str | None = None
    thumbnail_url: str | None = None
    created_at: datetime | None = None
    destroyed_at: datetime | None = None
    sender_id: int | None = None
    from_email: str | None = None
    comments_count: int | None = None


@dataclass(frozen=True, kw_only=True)
class MessagePage:
    """One page from ``GET /api/frames/{id}/messages`` with pagination metadata.

    Attributes:
        messages: Photos and videos on this page, newest first.
        next_page_token: Cursor for the next page, or ``None`` if this is the
            last page.
        current_page: Page number from ``meta.current_page``, if present.
        num_pages: Total page count from ``meta.num_pages``, if present.
    """

    messages: list[Message] = field(default_factory=list)
    next_page_token: str | None = None
    current_page: int | None = None
    num_pages: int | None = None


@dataclass(frozen=True, kw_only=True)
class MealCategory(ApiObject):
    """A category in the meal planner: Breakfast, Lunch, Dinner, or Snack.

    Each frame comes with these four categories, and all recipes use them. We did
    not find a way to create more.
    """

    label: str | None = None
    color: str | None = None
    emoji_icon: str | None = None
    enabled: bool | None = None
    position: int | None = None


@dataclass(frozen=True, kw_only=True)
class MealSitting(ApiObject):
    """A planned meal placed in a meal category slot on a date."""

    summary: str | None = None
    description: str | None = None
    note: str | None = None
    rrule: str | None = None
    draft: bool | None = None
    recurring: bool | None = None
    meal_category_id: str | None = field(default=None, metadata=relationship("meal_category"))
    meal_recipe_id: str | None = field(default=None, metadata=relationship("meal_recipe"))

    @classmethod
    def from_resource(cls, resource: dict[str, Any]) -> MealSitting:
        """Create a sitting from a JSON:API resource, falling back to attribute ids."""
        sitting = super().from_resource(resource)
        attrs = resource.get("attributes") or {}
        updates: dict[str, Any] = {}
        if sitting.meal_category_id is None and attrs.get("meal_category_id") is not None:
            updates["meal_category_id"] = str(attrs["meal_category_id"])
        if sitting.meal_recipe_id is None and attrs.get("meal_recipe_id") is not None:
            updates["meal_recipe_id"] = str(attrs["meal_recipe_id"])
        if updates:
            for key, val in updates.items():
                object.__setattr__(sitting, key, val)
        return sitting


@dataclass(frozen=True, kw_only=True)
class Recipe(ApiObject):
    """A recipe in the frame's meal planner.

    The name of the recipe is :attr:`summary`, not ``title``. :attr:`description`
    is one text field that contains the ingredients and the instructions. The app
    writes it like this::

        Ingredients:
        - Cereal
        - Milk

        Instructions:
        1. Pour milk over cereal and enjoy.

    The API does not check this format, and there is no separate list of
    ingredients. If you call
    :meth:`~pyskylight.Skylight.add_recipe_to_grocery_list`, the Skylight server
    converts the text to list items.
    """

    summary: str | None = None
    description: str | None = None
    draft: bool | None = None
    meal_category_id: str | None = field(default=None, metadata=relationship("meal_category"))


@dataclass(frozen=True, kw_only=True)
class Frame(ApiObject):
    """A Skylight frame: the devices, calendar, and content of one household."""

    name: str | None = None
    household_name: str | None = None
    timezone: str | None = None
    access: str | None = None
    mine: bool | None = None
    plus: bool | None = None
    activated: bool | None = None
    activated_at: datetime | None = None
    user_created_at: datetime | None = None
    destroyed_at: datetime | None = None
    apps: list[str] = field(default_factory=list)
    feature_bundle: dict[str, Any] = field(default_factory=dict)
    brightness: int | None = None
    blur_effect: bool | None = None
    current_album_id: int | None = None
    currently_sleeping: bool | None = None
    sleep_mode_on: bool | None = None
    sleeps_at: str | None = None
    wakes_at: str | None = None
    slideshow_speed: int | None = None
    slideshow_style: int | None = None
    side_by_side: bool | None = None
    show_caption: bool | None = None
    show_heart: bool | None = None
    start_sound: bool | None = None
    message_viewability: str | None = None
    notification_email: str | None = None
    open_to_public: bool | None = None
    share_token: str | None = None
    gift_status: str | None = None
    gift_recipient_name: str | None = None
    trialing: bool | None = None
    trial_expires_at: datetime | None = None
    plus_trial_offers: list[dict[str, Any]] | None = None
    assistant_household_id: str | None = None
    hardware_model: str | None = None
    owner_name: str | None = None
    owner_birthday: date | None = None
    device_ids: list[str] = field(default_factory=list, metadata=relationships("devices"))
    user_id: str | None = field(default=None, metadata=relationship("user"))


@dataclass(frozen=True, kw_only=True)
class Device(ApiObject):
    """A physical Skylight device that belongs to a frame.

    Attributes:
        role: ``"buddy"`` for a Skylight Buddy. ``None`` for a calendar or photo
            display. See :attr:`is_buddy`.
    """

    name: str | None = None
    role: str | None = None
    activated: bool | None = None
    timezone: str | None = None
    category_id: int | None = None
    brightness: int | None = None
    blur_effect: bool | None = None
    current_album_id: int | None = None
    currently_sleeping: bool | None = None
    sleep_mode: str | None = None
    sleep_mode_on: bool | None = None
    sleeps_at: str | None = None
    wakes_at: str | None = None
    sleep_sound: str | None = None
    sleep_sound_volume: int | None = None
    nightlight: bool | None = None
    nightlight_brightness: int | None = None
    nightlight_color: str | None = None
    slideshow_speed: int | None = None
    slideshow_style: int | None = None
    side_by_side: bool | None = None
    show_caption: bool | None = None
    show_heart: bool | None = None
    start_sound: bool | None = None

    @property
    def is_buddy(self) -> bool:
        """True for a Skylight Buddy, false for a calendar or photo frame.

        Check this before you offer nightlight or sleep sound settings. Only a
        Buddy has these features. But for a calendar display, the API also returns
        these settings and stores new values. The API rejects only alarms. The
        Skylight app uses ``role`` to identify a Buddy, so use it in your
        application too. See ``docs/api-notes.md``.
        """
        return self.role == "buddy"


@dataclass(frozen=True, kw_only=True)
class Alarm(ApiObject):
    """An alarm on a device.

    This model has no typed fields, because we have not seen a real alarm. Read
    :attr:`attributes` instead.

    Only a Skylight Buddy has alarms. If you create an alarm on a calendar
    display, the API returns ``422 Device must be a buddy device`` and does not
    check the body. If you list the alarms on such a device, the list is empty.

    The code of the Skylight app contains these field names: ``time``, ``hour``,
    ``minute``, ``enabled``, ``volume``, ``sound``, ``label``, ``snoozable``,
    ``rrule``, ``fires_on``. We will not add them to this model until we can test
    them on a Buddy. See ``docs/api-notes.md``.
    """


@dataclass(frozen=True, kw_only=True)
class CalendarEvent(ApiObject):
    """A calendar event."""

    summary: str | None = None
    description: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    all_day: bool | None = None
    timezone: str | None = None
    location: str | None = None
    lat: float | None = None
    lng: float | None = None
    kind: str | None = None
    status: str | None = None
    source: str | None = None
    uid: str | None = None
    calendar_id: str | None = None
    master_event_id: str | None = None
    recurring: bool | None = None
    recurring_config: bool | None = None
    rrule: list[str] = field(default_factory=list)
    countdown_enabled: bool | None = None
    editable: bool | None = None
    owner_email: str | None = None
    invited_emails: list[str] = field(default_factory=list)
    supports_notification_settings: bool | None = None
    category_id: str | None = field(default=None, metadata=relationship("category"))
    category_ids: list[str] = field(default_factory=list, metadata=relationships("categories"))
    calendar_account_id: str | None = field(default=None, metadata=relationship("calendar_account"))


@dataclass(frozen=True, kw_only=True)
class SourceCalendar(ApiObject):
    """An external calendar that is synced to a frame."""

    label: str | None = None
    kind: str | None = None
    role: str | None = None
    source_id: str | None = None
    editable: bool | None = None
    default_for_new_events: bool | None = None
    calendar_account_id: str | None = field(default=None, metadata=relationship("calendar_account"))


@dataclass(frozen=True, kw_only=True)
class Reward(ApiObject):
    """A reward that a family member can get in exchange for points."""

    name: str | None = None
    description: str | None = None
    emoji_icon: str | None = None
    point_value: int | None = None
    redeemed_at: datetime | None = None
    respawn_on_redemption: bool | None = None
    origin: str | None = None
    category_id: str | None = field(default=None, metadata=relationship("category"))


@dataclass(frozen=True, kw_only=True)
class RewardPoint:
    """A family member's reward point balance.

    ``GET /api/frames/{id}/reward_points`` returns a plain JSON array, not a
    JSON:API document. For this reason, this class is not an :class:`ApiObject`.
    """

    category_id: int | None = None
    current_point_balance: int | None = None
    lifetime_points_earned: int | None = None
    raw: dict[str, Any] = field(repr=False, compare=False, default_factory=dict)

    @classmethod
    def from_response(cls, payload: Any) -> list[RewardPoint]:
        """Create a list of balances from the original response body."""
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return []
        return [
            cls(
                category_id=row.get("category_id"),
                current_point_balance=row.get("current_point_balance"),
                lifetime_points_earned=row.get("lifetime_points_earned"),
                raw=row,
            )
            for row in rows
            if isinstance(row, dict)
        ]


@dataclass(frozen=True, kw_only=True)
class Nudge(ApiObject):
    """A nudge (Message): text rendered full-screen on a frame, optionally read aloud."""

    nudge_id: int | None = field(default=None, metadata=alias("id"))
    body: str | None = None
    deliver_at: datetime | None = None
    recurring: bool | None = None
    recurring_until: datetime | None = None
    rrule: str | None = None
    voice_kind: str | None = None
    audio_url: str | None = None
    all_profiles: bool | None = None
    all_devices: bool | None = None
    category_ids: list[str] = field(default_factory=list, metadata=relationships("categories"))
    device_ids: list[str] = field(default_factory=list, metadata=relationships("devices"))
    sender_category_id: str | None = field(default=None, metadata=relationship("sender_category"))


@dataclass(frozen=True, kw_only=True)
class NudgeDelivery(ApiObject):
    """A record in the nudge delivery ledger showing what rendered on a frame."""

    nudge_id: str | None = None
    body: str | None = None
    deliver_at: datetime | None = None
    voice_kind: str | None = None
    sender_category_id: int | None = None
    recipient_category_ids: list[int] = field(default_factory=list)
    target_device_ids: list[int] = field(default_factory=list)
    all_profiles: bool | None = None
    all_devices: bool | None = None
    audio_url: str | None = None
    device_id: int | None = None
    reaction: str | None = None


@dataclass(frozen=True, kw_only=True)
class User(ApiObject):
    """The user who is logged in.

    ``GET /api/user`` returned a plain object in our tests, not a JSON:API
    document. In that case, this class puts the user data into a resource dict,
    and :attr:`raw` contains that dict.
    """

    email: str | None = None
    name: str | None = None
    phone: str | None = None
    birthday: date | None = None
    created_at: datetime | None = None
    subscription_status: str | None = None
    plus_billing_provider: str | None = None
    was_plus_purchaser: bool | None = None
    trial_days_remaining: int | None = None
    trial_expires_at: datetime | None = None
    email_mfa_enabled: bool | None = None
    agreed_to_marketing: bool | None = None
    notification_preference: str | None = None
    profile: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_response(cls, payload: dict[str, Any]) -> User:
        """Create a user from a JSON:API document or a plain object."""
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict) and "attributes" in data:
            user = cls.from_resource(data)
        else:
            body: dict[str, Any] = data if isinstance(data, dict) else payload
            nested = body.get("user")
            attributes: dict[str, Any] = nested if isinstance(nested, dict) else body
            user = cls.from_resource(
                {
                    "type": "user",
                    "id": str(attributes.get("id", "")),
                    "attributes": attributes,
                }
            )
        if user.name is None and isinstance(name := user.profile.get("name"), str):
            # The display name is in the profile object, not in the user object.
            object.__setattr__(user, "name", name)
        return user


@dataclass(frozen=True, kw_only=True)
class Token:
    """An OAuth access token and the data that belongs to it.

    Attributes:
        access_token: Bearer token for API requests.
        refresh_token: Token that is used to get a new access token.
        expires_at: Time when the access token expires. This is calculated from
            ``expires_in`` when the token is received.
        token_type: The type of the token. We have only seen ``"Bearer"``.
    """

    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    token_type: str = "Bearer"

    @property
    def is_expired(self) -> bool:
        """True if the access token has expired."""
        if self.expires_at is None:
            return False
        return datetime.now(self.expires_at.tzinfo) >= self.expires_at
