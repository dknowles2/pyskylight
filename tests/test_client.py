"""Tests for the requests that the Skylight client sends, and for its responses."""

import logging
from datetime import UTC, datetime

import aiohttp
import pytest

from pyskylight import (
    ApiError,
    NotAuthorizedError,
    NotFoundError,
    RateLimitError,
    Skylight,
    TokenAuth,
)
from pyskylight.auth import Auth
from pyskylight.const import API_VERSION, USER_AGENT
from pyskylight.exceptions import AuthenticationError, SkylightError

FRAME = "5455113"


class RotatingAuth(Auth):
    """An auth handler that returns a new token after each refresh."""

    def __init__(self):
        self.token = "old"
        self.refreshes = 0

    async def access_token(self) -> str:
        return self.token

    async def refresh(self) -> str:
        self.refreshes += 1
        self.token = "new"
        return self.token


@pytest.fixture
async def client(api):
    async with Skylight(TokenAuth("t0k3n"), base_url=api.url) as skylight:
        yield skylight


async def test_request_headers(client, api):
    api.queue({"data": []})
    await client.get_colors()

    headers = api.last.headers
    assert api.last.path == "/api/colors"
    assert headers["Authorization"] == "Bearer t0k3n"
    assert headers["Skylight-Api-Version"] == API_VERSION
    assert headers["User-Agent"] == USER_AGENT
    assert headers["Accept"] == "application/json"


async def test_get_chores_builds_query(client, api):
    api.queue(
        {
            "data": [
                {
                    "type": "chore",
                    "id": "1-2025-08-25",
                    "attributes": {"summary": "Recycling", "start": "2025-08-25"},
                }
            ]
        }
    )
    chores = await client.get_chores(
        FRAME,
        after="2025-08-25",
        before="2025-08-29",
        include_late=True,
        linked_to_profile=True,
    )
    assert [c.summary for c in chores] == ["Recycling"]
    assert api.last.path == f"/api/frames/{FRAME}/chores"
    assert api.last.query == {
        "after": "2025-08-25",
        "before": "2025-08-29",
        "include_late": "true",
        "filter": "linked_to_profile",
    }


async def test_get_chores_omits_unset_query_params(client, api):
    api.queue({"data": []})
    await client.get_chores(FRAME)
    assert api.last.query == {}


async def test_create_chore_sends_flat_body(client, api):
    api.queue({"data": {"type": "chore", "id": "9", "attributes": {"summary": "Dishes"}}})
    chore = await client.create_chore(FRAME, "Dishes", 77, start="2025-08-29", start_time="10:00")
    assert chore.id == "9"
    assert api.last.method == "POST"
    assert api.last.path == f"/api/frames/{FRAME}/chores"
    # The body is a simple JSON object, not a JSON:API document. This endpoint
    # takes `category_id` and rejects `category_ids`.
    assert api.last.body == {
        "summary": "Dishes",
        "category_id": 77,
        "start": "2025-08-29",
        "start_time": "10:00",
    }


async def test_create_chores_uses_plural_category_ids(client, api):
    api.queue({"data": {"type": "chore", "id": "9", "attributes": {}}})
    await client.create_chores(
        FRAME, "Dishes", [77, 78], start="2025-08-29", recurrence_set="RRULE:FREQ=DAILY"
    )
    assert api.last.path == f"/api/frames/{FRAME}/chores/create_multiple"
    assert api.last.body == {
        "summary": "Dishes",
        "category_ids": ["77", "78"],
        "start": "2025-08-29",
        "recurrence_set": ["RRULE:FREQ=DAILY"],
    }


async def test_create_nudge_requires_body_and_deliver_at(client, api):
    api.queue(
        {
            "data": {
                "type": "nudge",
                "id": "9760",
                "attributes": {
                    "body": "Brush teeth",
                    "all_profiles": False,
                    "all_devices": True,
                    "voice_kind": "kirk_voice",
                },
                "relationships": {
                    "categories": {"data": [{"type": "category", "id": "77"}]},
                    "devices": {"data": [{"type": "device", "id": "42"}]},
                    "sender_category": {"data": None},
                },
            }
        }
    )
    nudge = await client.create_nudge(FRAME, "Brush teeth", "2026-08-08T09:00:00-05:00", [77])
    assert nudge.body == "Brush teeth"
    assert nudge.category_ids == ["77"]
    assert nudge.device_ids == ["42"]
    assert nudge.sender_category_id is None
    assert api.last.headers["Skylight-Api-Version"] == "2026-12-14"
    assert api.last.headers["Origin"] == "https://ourskylight.com"
    assert api.last.headers["Referer"] == "https://ourskylight.com/"
    assert api.last.body == {
        "body": "Brush teeth",
        "all_profiles": False,
        "all_devices": True,
        "sender_category_id": None,
        "deliver_at": "2026-08-08T09:00:00-05:00",
        "rrule": None,
        "voice_kind": "kirk_voice",
        "category_ids": [77],
    }


async def test_create_nudge_targeted_and_broadcast_and_update_and_deliveries(client, api):
    # Broadcast to all profiles and all devices
    api.queue({"data": {"type": "nudge", "id": "1", "attributes": {"body": "Dinner"}}})
    await client.create_nudge(
        FRAME,
        "Dinner",
        datetime(2026, 8, 8, 18, 0, tzinfo=UTC),
        voice_kind="silent",
    )
    assert api.last.body == {
        "body": "Dinner",
        "all_profiles": True,
        "all_devices": True,
        "sender_category_id": None,
        "deliver_at": "2026-08-08T18:00:00+00:00",
        "rrule": None,
        "voice_kind": "silent",
    }

    # Specific profile + specific device + repeat + sender
    api.queue({"data": {"type": "nudge", "id": "2", "attributes": {"body": "Bedtime"}}})
    await client.create_nudge(
        FRAME,
        "Bedtime",
        "2026-08-08T19:30:00-05:00",
        ["77"],
        all_devices=False,
        device_ids=[42],
        sender_category_id="99",
        rrule="FREQ=DAILY",
        recurring_until="2026-09-01",
    )
    assert api.last.body == {
        "body": "Bedtime",
        "all_profiles": False,
        "all_devices": False,
        "sender_category_id": 99,
        "deliver_at": "2026-08-08T19:30:00-05:00",
        "rrule": "FREQ=DAILY",
        "recurring_until": "2026-09-01",
        "voice_kind": "kirk_voice",
        "category_ids": [77],
        "device_ids": ["42"],
    }

    # PATCH update preserves explicit None and validates fields
    api.queue(
        {"data": {"type": "nudge", "id": "2", "attributes": {"body": "Bedtime", "rrule": None}}}
    )
    updated = await client.update_nudge(
        FRAME,
        "2",
        deliver_at="2026-08-08T20:00:00Z",
        all_profiles=False,
        all_devices=False,
        category_ids=["77"],
        device_ids=[42],
        sender_category_id="99",
        voice_kind="parent_voice",
        rrule=None,
        recurring_until="2026-10-01",
    )
    assert updated.id == "2"
    assert api.last.method == "PATCH"
    assert api.last.headers["Skylight-Api-Version"] == "2026-12-14"
    assert api.last.body["rrule"] is None
    assert api.last.body["category_ids"] == [77]
    assert api.last.body["device_ids"] == ["42"]
    assert api.last.body["sender_category_id"] == 99

    # Delivery ledger
    api.queue(
        {
            "data": [
                {
                    "type": "nudge_delivery",
                    "id": "500",
                    "attributes": {
                        "nudge_id": 2,
                        "body": "Bedtime",
                        "deliver_at": "2026-08-08T20:00:00Z",
                        "voice_kind": "parent_voice",
                        "recipient_category_ids": [77],
                        "target_device_ids": [42],
                        "all_profiles": False,
                        "all_devices": False,
                    },
                }
            ]
        }
    )
    deliveries = await client.get_nudge_deliveries(
        FRAME, "2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z"
    )
    assert len(deliveries) == 1
    assert deliveries[0].nudge_id == "2"
    assert deliveries[0].target_device_ids == [42]
    assert api.last.headers["Skylight-Api-Version"] == "2026-12-14"


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"body": "   "}, "body must not be blank"),
        ({"deliver_at": "2026-08-08T09:00:00"}, "timezone offset"),
        ({"deliver_at": datetime(2026, 8, 8, 9, 0)}, "timezone-aware"),
        ({"deliver_at": "not-a-date"}, "not a valid ISO 8601"),
        ({"deliver_at": ""}, "offset-aware ISO 8601"),
        ({"all_profiles": True, "category_ids": [77]}, "all_profiles=True"),
        ({"all_profiles": True, "category_ids": []}, "all_profiles=True"),
        ({"all_profiles": False, "category_ids": None}, "category_ids is required"),
        ({"all_profiles": False, "category_ids": []}, "must not be empty"),
        ({"all_profiles": False, "category_ids": "77"}, "sequence of positive integer"),
        ({"all_profiles": False, "category_ids": bytearray(b"12")}, "sequence of positive integer"),
        ({"all_profiles": False, "category_ids": [True]}, "positive integer category id"),
        ({"all_profiles": False, "category_ids": [0]}, "positive integer category id"),
        ({"all_profiles": False, "category_ids": [-1]}, "positive integer category id"),
        ({"all_profiles": False, "category_ids": ["abc"]}, "positive integer category id"),
        ({"all_profiles": False, "category_ids": ["٣"]}, "positive integer category id"),
        ({"all_devices": True, "device_ids": ["42"]}, "all_devices=True"),
        ({"all_devices": True, "device_ids": []}, "all_devices=True"),
        ({"all_devices": False, "device_ids": None}, "device_ids is required"),
        ({"all_devices": False, "device_ids": []}, "must not be empty"),
        ({"all_devices": False, "device_ids": "42"}, "sequence of device ids"),
        ({"all_devices": False, "device_ids": bytearray(b"42")}, "sequence of device ids"),
        ({"all_devices": False, "device_ids": [True]}, "string or int"),
        ({"all_devices": False, "device_ids": [3.14]}, "string or int"),
        ({"all_devices": False, "device_ids": [0]}, "must be positive"),
        ({"all_devices": False, "device_ids": ["  "]}, "must not be blank"),
        ({"rrule": ["FREQ=DAILY"]}, "rrule must be a string or None"),
        ({"voice_kind": "unknown"}, "voice_kind must be one of"),
        ({"voice_kind": None}, "voice_kind must be one of"),
        ({"all_profiles": "yes"}, "all_profiles must be a bool"),
    ],
)
async def test_create_nudge_rejects_invalid_wire_shapes(client, kwargs, match):
    params = {
        "frame_id": FRAME,
        "body": "Hello",
        "deliver_at": "2026-08-08T09:00:00Z",
        **kwargs,
    }
    with pytest.raises(ValueError, match=match):
        await client.create_nudge(**params)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"body": ""}, "body must not be blank"),
        ({"body": None}, "body must not be blank"),
        ({"all_profiles": True, "category_ids": [77]}, "all_profiles=True"),
        ({"all_profiles": True, "category_ids": []}, "all_profiles=True"),
        ({"category_ids": []}, "must not be empty"),
        ({"all_devices": True, "device_ids": ["42"]}, "all_devices=True"),
        ({"all_devices": True, "device_ids": []}, "all_devices=True"),
        ({"device_ids": []}, "must not be empty"),
        ({"rrule": ["FREQ=DAILY"]}, "rrule must be a string or None"),
        ({"voice_kind": None}, "voice_kind must be one of"),
    ],
)
async def test_update_nudge_rejects_invalid_wire_shapes(client, kwargs, match):
    with pytest.raises(ValueError, match=match):
        await client.update_nudge(FRAME, "2", **kwargs)


async def test_request_merges_mixed_case_headers(client, api):
    api.queue({"data": []})
    await client.request(
        "GET",
        "/api/colors",
        headers={"user-agent": "A", "User-Agent": "B", "X-Foo": "1", "x-foo": "2"},
    )
    assert api.last.headers["User-Agent"] == "B"
    assert api.last.headers["x-foo"] == "2"


async def test_create_album_uses_title(client, api):
    api.queue({"data": {"type": "album", "id": "1", "attributes": {}}})
    await client.create_album(FRAME, "Vacation")
    assert api.last.body == {"title": "Vacation"}


async def test_get_list_resolves_items_and_sections(client, api):
    api.queue(
        {
            "data": {
                "type": "list",
                "id": "3",
                "attributes": {"label": "Grocery List", "kind": "shopping"},
                "relationships": {"list_items": {"data": [{"type": "list_item", "id": "7"}]}},
            },
            "meta": {"sections": [{"name": "Produce"}]},
            "included": [{"type": "list_item", "id": "7", "attributes": {"label": "Milk"}}],
        }
    )
    grocery = await client.get_list(FRAME, 3)
    assert grocery.label == "Grocery List"
    assert grocery.list_item_ids == ["7"]
    assert [i.label for i in grocery.items] == ["Milk"]
    assert grocery.sections == [{"name": "Produce"}]


async def test_get_messages_is_the_photo_feed(client, api):
    api.queue(
        {
            "data": [
                {
                    "type": "message",
                    "id": "1824704026",
                    "attributes": {
                        "asset_type": "photo",
                        "asset_url": "https://cdn.example/photo.jpg?Expires=1786752000",
                        "thumbnail_url": "https://cdn.example/thumb.jpg?Expires=1786752000",
                        "caption": "Beach day",
                        "created_at": "2026-08-08T21:43:58.947Z",
                        "from_email": "gran@example.com",
                    },
                }
            ],
            "meta": {"current_page": 1, "num_pages": 6},
        }
    )
    messages = await client.get_messages(FRAME, page=2)

    assert [m.caption for m in messages] == ["Beach day"]
    assert messages[0].asset_type == "photo"
    assert messages[0].created_at.year == 2026
    # The page size is always 30. Only `page` has an effect.
    assert api.last.query == {"page": "2"}


async def test_get_meal_recipes_resolves_its_category(client, api):
    api.queue(
        {
            "data": [
                {
                    "type": "meal_recipe",
                    "id": "67098089",
                    # The name is in `summary`. There is no title field.
                    "attributes": {
                        "summary": "Milk & Cereal",
                        "description": "Ingredients:\n- Cereal\n- Milk\n",
                        "draft": False,
                    },
                    "relationships": {
                        "meal_category": {"data": {"type": "meal_category", "id": "9354302"}}
                    },
                }
            ],
            "included": [
                {
                    "type": "meal_category",
                    "id": "9354302",
                    "attributes": {"label": "Breakfast"},
                }
            ],
        }
    )
    recipes = await client.get_meal_recipes(FRAME)

    assert [r.summary for r in recipes] == ["Milk & Cereal"]
    assert recipes[0].meal_category_id == "9354302"
    assert api.last.query["include"] == "meal_category"


async def test_create_meal_recipe_requires_a_category(client, api):
    api.queue({"data": {"type": "meal_recipe", "id": "1", "attributes": {"summary": "Tacos"}}})
    recipe = await client.create_meal_recipe(
        FRAME, "Tacos", 9354304, description="Ingredients:\n- Tortillas\n"
    )

    assert recipe.summary == "Tacos"
    # If meal_category_id is missing, the API returns a 422 that does not name the
    # field. For this reason, it is a required argument and not part of **fields.
    assert api.last.body == {
        "summary": "Tacos",
        "meal_category_id": "9354304",
        "description": "Ingredients:\n- Tortillas\n",
    }


async def test_get_meal_categories(client, api):
    api.queue(
        {
            "data": [
                {"type": "meal_category", "id": "1", "attributes": {"label": "Breakfast"}},
                {"type": "meal_category", "id": "3", "attributes": {"label": "Dinner"}},
            ]
        }
    )
    assert [c.label for c in await client.get_meal_categories(FRAME)] == ["Breakfast", "Dinner"]


async def test_complete_chore_uses_complete_not_completed(client, api):
    api.queue({"data": {"type": "chore", "id": "9", "attributes": {"status": "pending"}}})
    await client.complete_chore(FRAME, 9, instance_date="2025-08-25")

    assert api.last.method == "PUT"
    assert api.last.path == f"/api/frames/{FRAME}/chores/9/completions"
    # The API rejects "completed". For an assigned chore, it also rejects
    # category_id.
    assert api.last.body == {"status": "complete", "instance_date": "2025-08-25"}


async def test_uncomplete_chore_omits_instance_date_when_unset(client, api):
    api.queue({"data": {"type": "chore", "id": "9", "attributes": {}}})
    await client.uncomplete_chore(FRAME, 9)
    assert api.last.body == {"status": "pending"}


async def test_completing_a_timed_chore_sends_instance_time(client, api):
    # If a chore has a time of day, the date does not fully identify the
    # occurrence. Without the time, the API returns 422 instance_time can't be
    # blank.
    api.queue({"data": {"type": "chore", "id": "9", "attributes": {}}})
    await client.complete_chore(FRAME, 9, instance_date="2026-08-09", instance_time="06:00")
    assert api.last.body == {
        "status": "complete",
        "instance_date": "2026-08-09",
        "instance_time": "06:00",
    }


async def test_uncompleting_a_timed_chore_sends_instance_time(client, api):
    api.queue({"data": {"type": "chore", "id": "9", "attributes": {}}})
    await client.uncomplete_chore(FRAME, 9, instance_date="2026-08-09", instance_time="20:00")
    assert api.last.body == {
        "status": "pending",
        "instance_date": "2026-08-09",
        "instance_time": "20:00",
    }


async def test_move_chore_requires_before_or_after(client, api):
    api.queue({})
    await client.move_chore(FRAME, 9, after=10)
    assert api.last.path == f"/api/frames/{FRAME}/chores/9/move"
    assert api.last.body == {"position": {"after": "10"}}

    with pytest.raises(ValueError, match="exactly one"):
        await client.move_chore(FRAME, 9)
    with pytest.raises(ValueError, match="exactly one"):
        await client.move_chore(FRAME, 9, before=1, after=2)


async def test_delete_chore_passes_apply_to(client, api):
    api.queue(None, status=204)
    await client.delete_chore(FRAME, 9, apply_to="all")

    assert api.last.method == "DELETE"
    assert api.last.body == {"apply_to": "all"}


async def test_delete_chore_omits_apply_to_for_one_time_chores(client, api):
    api.queue(None, status=204)
    await client.delete_chore(FRAME, 9)
    # For a one-time chore, the API rejects a request that contains apply_to.
    assert api.last.body is None


async def test_create_chores_and_rewards_return_collections(client, api):
    api.queue(
        {
            "data": [
                {"type": "chore", "id": "1", "attributes": {"summary": "Dishes"}},
                {"type": "chore", "id": "2", "attributes": {"summary": "Dishes"}},
            ]
        }
    )
    chores = await client.create_chores(FRAME, "Dishes", [77, 78])
    assert [c.id for c in chores] == ["1", "2"]

    api.queue({"data": [{"type": "reward", "id": "5", "attributes": {"name": "Ice cream"}}]})
    rewards = await client.create_rewards(FRAME, "Ice cream", 5, [77])
    assert [r.name for r in rewards] == ["Ice cream"]


async def test_calendar_events_join_include_list(client, api):
    api.queue({"data": []})
    await client.get_calendar_events(
        FRAME,
        "2025-09-01",
        "2025-09-30",
        timezone="America/Los_Angeles",
        include=["categories", "calendar_account"],
    )
    assert api.last.query == {
        "date_min": "2025-09-01",
        "date_max": "2025-09-30",
        "timezone": "America/Los_Angeles",
        "include": "categories,calendar_account",
    }


async def test_304_returns_empty_list(client, api):
    api.queue(None, status=304)
    assert await client.get_categories(FRAME) == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, NotFoundError), (429, RateLimitError), (500, ApiError)],
)
async def test_error_statuses(client, api, status, expected):
    api.queue({"errors": ["boom"]}, status=status)
    with pytest.raises(expected) as excinfo:
        await client.get_user()
    assert excinfo.value.status == status
    assert excinfo.value.errors == ["boom"]
    assert "boom" in str(excinfo.value)


async def test_401_triggers_one_refresh_then_succeeds(api):
    auth = RotatingAuth()
    api.queue({"errors": ["Invalid token"]}, status=401)
    api.queue({"user": {"id": 1, "email": "me@example.com"}})

    async with Skylight(auth, base_url=api.url) as client:
        user = await client.get_user()

    assert auth.refreshes == 1
    assert user.email == "me@example.com"
    assert api.requests[0].headers["Authorization"] == "Bearer old"
    assert api.requests[1].headers["Authorization"] == "Bearer new"


async def test_401_twice_raises_not_authorized(api):
    api.queue({"errors": ["Invalid token"]}, status=401)
    api.queue({"errors": ["Invalid token"]}, status=401)

    async with Skylight(RotatingAuth(), base_url=api.url) as client:
        with pytest.raises(NotAuthorizedError, match="Invalid token"):
            await client.get_user()


async def test_401_with_static_token_reports_auth_failure(client, api):
    api.queue({"errors": ["Invalid token"]}, status=401)
    with pytest.raises(AuthenticationError):
        await client.get_user()


async def test_supplied_session_is_not_closed(api):
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with Skylight(TokenAuth("t"), session=session, base_url=api.url) as client:
            api.queue({"data": []})
            await client.get_frames()
        assert not session.closed


# --- request handling --------------------------------------------------------


async def test_datetime_and_sequence_query_params(client, api):
    api.queue({"data": []})
    await client.get_rewards(FRAME, redeemed_at_min=datetime(2026, 8, 7, 12, 0, tzinfo=UTC))
    assert api.last.query == {"redeemed_at_min": "2026-08-07T12:00:00+00:00"}


async def test_closed_supplied_session_is_reported(api):
    session = aiohttp.ClientSession()
    await session.close()
    client = Skylight(TokenAuth("t"), session=session, base_url=api.url)
    with pytest.raises(SkylightError, match="closed"):
        await client.get_colors()


async def test_empty_and_non_json_bodies(client, api):
    api.queue(None, status=200)
    assert await client.get_household_config(FRAME) is None

    api.queue_raw("<html>not json</html>", status=200, content_type="text/html")
    with pytest.raises(ApiError, match=r"unexpected non-JSON response \(HTML"):
        await client.get_household_config(FRAME)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"errors": ["first", "second"]}, "first; second"),
        ({"errors": [{"detail": "detailed"}]}, "detailed"),
        ({"errors": [{"title": "titled"}]}, "titled"),
        ({"error_description": "described"}, "described"),
        ({"error": "short"}, "short"),
        ({"message": "messaged"}, "messaged"),
        # Errors about specific fields. The message must include the field name,
        # because "must be blank" does not say which field is wrong. The chore
        # completions endpoint returns this format.
        ({"errors": {"status": ["is not included in the list"]}}, "status is not included"),
        ({"errors": {"instance_date": ["must be blank"]}}, "instance_date must be blank"),
        (
            {"errors": {"summary": ["can't be blank"], "start": ["is invalid"]}},
            "summary can't be blank; start is invalid",
        ),
        # The error for a field is a string, not a list.
        ({"errors": {"base": "boom"}}, "base boom"),
        ({"errors": [42]}, "42"),
    ],
)
async def test_error_message_extraction(client, api, body, expected):
    api.queue(body, status=422)
    with pytest.raises(ApiError) as excinfo:
        await client.get_user()
    assert expected in str(excinfo.value)
    assert excinfo.value.status == 422
    assert excinfo.value.url.endswith("/api/user")


async def test_field_errors_are_flattened_onto_the_exception(client, api):
    api.queue({"errors": {"instance_date": ["must be blank"]}}, status=422)
    with pytest.raises(ApiError) as excinfo:
        await client.get_user()
    assert excinfo.value.errors == ["instance_date must be blank"]


async def test_unrecognized_error_body_falls_back_to_the_status(client, api):
    api.queue({"nothing": "we know about"}, status=422)
    with pytest.raises(ApiError) as excinfo:
        await client.get_user()
    assert excinfo.value.status == 422
    assert excinfo.value.errors == []


async def test_non_dict_error_body(client, api):
    api.queue(["unexpected"], status=500)
    with pytest.raises(ApiError) as excinfo:
        await client.get_user()
    assert excinfo.value.errors == []


# --- device settings ---------------------------------------------------------


async def test_update_device_sends_a_flat_body(client, api):
    api.queue({"data": {"type": "device", "id": "9", "attributes": {"brightness": 180}}})
    device = await client.update_device(FRAME, 9, brightness=180, nightlight=True)

    assert device.brightness == 180
    assert api.last.method == "PUT"
    assert api.last.path == f"/api/frames/{FRAME}/devices/9"
    assert api.last.body == {"brightness": 180, "nightlight": True}


async def test_rename_device_goes_through_update_device(client, api):
    api.queue({"data": {"type": "device", "id": "9", "attributes": {"name": "Bedroom"}}})
    device = await client.rename_device(FRAME, 9, "Bedroom")

    assert device.name == "Bedroom"
    assert api.last.body == {"name": "Bedroom"}


async def test_nightlight_colors_are_enumerated():
    from pyskylight.models import NightlightColor

    # A real display accepts these values. It rejects white, warm, and purple.
    assert NightlightColor.ALL == ("off", "red", "orange", "yellow", "green", "blue", "pink")
    assert NightlightColor.OFF in NightlightColor.ALL


async def test_requests_are_logged_without_secrets(client, api, caplog):
    """The debug log must contain the endpoint, but no private data.

    Without the endpoint, the log shows only the status of a failed request. That
    is not sufficient to find the problem.
    """
    caplog.set_level(logging.DEBUG, logger="pyskylight.client")
    api.queue({"data": []})

    await client.get_categories(FRAME)

    logged = [record.getMessage() for record in caplog.records]
    assert any(f"GET /api/frames/{FRAME}/categories -> 200" in line for line in logged)
    # Every request has a header that contains the bearer token.
    assert not any("t0k3n" in line for line in logged)


async def test_a_failing_request_is_logged_with_its_status(client, api, caplog):
    """The client logs the status before it raises the error."""
    caplog.set_level(logging.DEBUG, logger="pyskylight.client")
    api.queue({"errors": ["boom"]}, status=500)

    with pytest.raises(ApiError) as err:
        await client.get_categories(FRAME)

    assert err.value.url.endswith(f"/api/frames/{FRAME}/categories")
    assert any("-> 500" in record.getMessage() for record in caplog.records)


async def test_device_sleep_and_buddy_controls(client, api):
    api.queue({"success": True})
    assert await client.set_device_sleeping(FRAME, 9, True) == {"success": True}
    assert api.last.method == "POST"
    assert api.last.path == f"/api/frames/{FRAME}/devices/9/start_sleep"

    api.queue({"success": True})
    assert await client.set_device_sleeping(FRAME, 9, False) == {"success": True}
    assert api.last.method == "POST"
    assert api.last.path == f"/api/frames/{FRAME}/devices/9/end_sleep"

    api.queue({"data": {"id": "9", "attributes": {"foo": "bar"}}})
    await client.get_device_config(FRAME, 9)
    assert api.last.path == f"/api/frames/{FRAME}/devices/9/device_config"

    api.queue({"data": {"id": "9", "attributes": {"foo": "baz"}}})
    await client.update_device_config(FRAME, 9, foo="baz")
    assert api.last.method == "PATCH"
    assert api.last.path == f"/api/frames/{FRAME}/devices/9/device_config"
    assert api.last.body == {"foo": "baz"}

    api.queue({"data": []})
    await client.get_sleep_schedule_blocks(FRAME, 9)
    assert api.last.path == f"/api/frames/{FRAME}/devices/9/sleep_schedule_blocks"

    api.queue({"data": {"id": "1"}})
    await client.create_sleep_schedule_block(FRAME, 9, wake_time="07:00")
    assert api.last.method == "POST"
    assert api.last.body == {"wake_time": "07:00"}

    api.queue({"data": {"id": "1"}})
    await client.update_sleep_schedule_block(FRAME, 9, 1, wake_time="07:30")
    assert api.last.method == "PATCH"
    assert api.last.path == f"/api/frames/{FRAME}/devices/9/sleep_schedule_blocks/1"
    assert api.last.body == {"wake_time": "07:30"}

    api.queue(None, status=204)
    await client.delete_sleep_schedule_block(FRAME, 9, 1)
    assert api.last.method == "DELETE"
    assert api.last.path == f"/api/frames/{FRAME}/devices/9/sleep_schedule_blocks/1"


async def test_meals_crud_and_sittings(client, api):
    from datetime import date

    api.queue(
        {
            "data": {
                "type": "meal_category",
                "id": "3",
                "attributes": {"label": "Dinner", "emoji_icon": "🍝", "enabled": False},
            }
        }
    )
    cat = await client.update_meal_category(FRAME, 3, enabled=False)
    assert cat.emoji_icon == "🍝"
    assert cat.enabled is False
    assert api.last.method == "PATCH"
    assert api.last.path == f"/api/frames/{FRAME}/meals/categories/3"
    assert api.last.body == {"enabled": False}

    api.queue({"data": {"type": "meal_recipe", "id": "55", "attributes": {"summary": "Soup"}}})
    recipe = await client.get_meal_recipe(FRAME, 55)
    assert recipe.summary == "Soup"
    assert api.last.path == f"/api/frames/{FRAME}/meals/recipes/55"

    api.queue(
        {"data": {"type": "meal_recipe", "id": "55", "attributes": {"summary": "Lemon Soup"}}}
    )
    updated = await client.update_meal_recipe(FRAME, 55, summary="Lemon Soup", meal_category_id=3)
    assert updated.summary == "Lemon Soup"
    assert api.last.method == "PATCH"
    assert api.last.path == f"/api/frames/{FRAME}/meals/recipes/55"
    assert api.last.body == {"summary": "Lemon Soup", "meal_category_id": "3"}

    api.queue({"data": {"id": "55"}})
    await client.add_recipe_to_grocery_list(FRAME, 55)
    assert api.last.body == {}

    api.queue(None, status=204)
    await client.delete_meal_recipe(FRAME, 55)
    assert api.last.method == "DELETE"
    assert api.last.path == f"/api/frames/{FRAME}/meals/recipes/55"

    # Also verifies attributes fallback when relationships are omitted
    api.queue(
        {
            "data": [
                {
                    "type": "meal_sitting",
                    "id": "88",
                    "attributes": {
                        "summary": "Lemon Soup",
                        "meal_category_id": 3,
                        "meal_recipe_id": 55,
                    },
                }
            ]
        }
    )
    sittings = await client.create_meal_sitting(
        FRAME, datetime(2027, 1, 8, 12, 30, tzinfo=UTC), 3, 55
    )
    assert len(sittings) == 1
    assert sittings[0].id == "88"
    assert sittings[0].meal_category_id == "3"
    assert sittings[0].meal_recipe_id == "55"
    assert api.last.body == {
        "date": "2027-01-08",
        "meal_category_id": "3",
        "meal_recipe_id": "55",
    }

    with pytest.raises(ValueError, match="sitting_date"):
        await client.create_meal_sitting(FRAME, "2027-01-08", 3, 55, date="2027-01-09")

    # Default date in PUT body + datetime formatting in path
    api.queue({"data": [{"type": "meal_sitting", "id": "88"}]})
    await client.update_meal_sitting(
        FRAME, 88, datetime(2027, 1, 8, 12, 0, tzinfo=UTC), meal_category_id=3, meal_recipe_id=56
    )
    assert api.last.method == "PUT"
    assert api.last.path == f"/api/frames/{FRAME}/meals/sittings/88/instances/2027-01-08"
    assert api.last.body == {"date": "2027-01-08", "meal_category_id": "3", "meal_recipe_id": "56"}

    # Moving a sitting to a new date formats date object cleanly
    api.queue({"data": [{"type": "meal_sitting", "id": "88"}]})
    await client.update_meal_sitting(
        FRAME, 88, date(2027, 1, 8), date=date(2027, 1, 9), meal_category_id=3, meal_recipe_id=56
    )
    assert api.last.body == {"date": "2027-01-09", "meal_category_id": "3", "meal_recipe_id": "56"}

    api.queue(None, status=204)
    await client.delete_meal_sitting(FRAME, 88, datetime(2027, 1, 8, 12, 0, tzinfo=UTC))
    assert api.last.method == "DELETE"
    assert api.last.path == f"/api/frames/{FRAME}/meals/sittings/88/instances/2027-01-08"

    api.queue({"data": []})
    await client.get_meal_sittings(FRAME, "2027-01-01", "2027-01-07")
    assert api.last.query["include"] == "meal_category,meal_recipe"


async def test_query_params_and_237_endpoints(client, api):
    api.queue({"data": []})
    await client.get_chores(FRAME, include_up_for_grabs=True)
    assert api.last.query == {"include_up_for_grabs": "true"}

    api.queue({"data": []})
    await client.get_chores(FRAME, include_up_for_grabs=False)
    assert api.last.query == {"include_up_for_grabs": "false"}

    api.queue({"data": []})
    await client.get_categories(FRAME, include_profiles=True)
    assert api.last.query == {"include_profiles": "true"}

    api.queue({"data": []})
    await client.get_categories(FRAME, include_profiles=False)
    assert api.last.query == {"include_profiles": "false"}

    # Default omits include; explicit include sends it
    api.queue({"data": {"type": "list", "id": "1", "attributes": {}}, "included": []})
    await client.get_list(FRAME, 1)
    assert api.last.query == {}

    api.queue({"data": {"type": "list", "id": "1", "attributes": {}}, "included": []})
    await client.get_list(FRAME, 1, include=["list_items"])
    assert api.last.query == {"include": "list_items"}

    api.queue({"data": []})
    await client.get_rewards(
        FRAME,
        redeemed_at_min="2026-01-01T00:00:00Z",
        redeemed_at_max=datetime(2026, 2, 1, 0, 0, tzinfo=UTC),
    )
    assert api.last.query == {
        "redeemed_at_min": "2026-01-01T00:00:00Z",
        "redeemed_at_max": "2026-02-01T00:00:00+00:00",
    }

    api.queue({"data": {"type": "chore", "id": "1", "attributes": {"status": "complete"}}})
    await client.complete_chore(
        FRAME,
        1,
        instance_date=datetime(2026, 8, 8, 9, 0, tzinfo=UTC),
        completed_on=datetime(2026, 8, 8, 10, 0, tzinfo=UTC),
    )
    assert api.last.body == {
        "status": "complete",
        "instance_date": "2026-08-08",
        "completed_on": "2026-08-08",
    }

    with pytest.raises(ValueError, match="completed_on"):
        await client.uncomplete_chore(FRAME, 1, completed_on="2026-08-08")
    with pytest.raises(ValueError, match="completed_on"):
        await client.set_chore_status(FRAME, 1, "pending", completed_on="2026-08-08")

    api.queue({"data": []})
    await client.get_messages(FRAME, page_token="MESSAGES_START", page=2)
    assert api.last.query == {"page_token": "MESSAGES_START", "page": "2"}

    api.queue(None, status=204)
    await client.delete_chores(FRAME, [1, "2"])
    assert api.last.method == "POST"
    assert api.last.path == f"/api/frames/{FRAME}/chores/destroy_multiple"
    assert api.last.body == {"ids": ["1", "2"]}

    with pytest.raises(ValueError, match="chore_ids"):
        await client.delete_chores(FRAME, [])

    api.queue({"data": {"id": "7"}})
    await client.get_linked_task_group(FRAME, 7)
    assert api.last.method == "GET"
    assert api.last.path == f"/api/frames/{FRAME}/linked_task_groups/7"

    api.queue({"data": ["10", "11"]})
    await client.get_message_ids(FRAME)
    assert api.last.method == "GET"
    assert api.last.path == f"/api/frames/{FRAME}/messages/all_ids"

    api.queue(None, status=204)
    await client.delete_messages(FRAME, [10, 11])
    assert api.last.method == "POST"
    assert api.last.path == f"/api/frames/{FRAME}/messages/destroy_multiple"
    assert api.last.body == {"ids": ["10", "11"]}

    with pytest.raises(ValueError, match="message_ids"):
        await client.delete_messages(FRAME, "10")

    api.queue({"data": {}})
    await client.copy_message_to_frames(FRAME, 10, ["999"])
    assert api.last.method == "POST"
    assert api.last.path == f"/api/frames/{FRAME}/messages/10/copy_to_frames"
    assert api.last.body == {"frame_ids": ["999"]}

    api.queue({"data": []})
    await client.get_message_comments(FRAME, 10)
    assert api.last.path == f"/api/frames/{FRAME}/messages/10/comments"

    api.queue({"data": {"id": "99"}})
    await client.create_message_comment(FRAME, 10, "Nice!", author_id=None)
    assert api.last.method == "POST"
    assert api.last.path == f"/api/frames/{FRAME}/messages/10/comments"
    assert api.last.body == {"body": "Nice!"}

    api.queue(None, status=204)
    await client.delete_message_comment(FRAME, 10, 99)
    assert api.last.method == "DELETE"
    assert api.last.path == f"/api/frames/{FRAME}/messages/10/comments/99"

    api.queue({"data": []})
    await client.get_message_likes(FRAME, 10)
    assert api.last.path == f"/api/frames/{FRAME}/messages/10/likes"

    api.queue({"data": {"id": "5"}})
    await client.update_album(FRAME, 5, title="Summer", cover_id=None)
    assert api.last.method == "PATCH"
    assert api.last.path == f"/api/frames/{FRAME}/albums/5"
    assert api.last.body == {"title": "Summer", "cover_id": None}

    api.queue({"data": {}})
    await client.add_messages_to_album(FRAME, 5, [10, 11])
    assert api.last.path == f"/api/frames/{FRAME}/albums/add_to"
    assert api.last.body == {"album_id": "5", "message_ids": ["10", "11"]}

    api.queue({"data": {}})
    await client.remove_messages_from_album(FRAME, 5, [10])
    assert api.last.path == f"/api/frames/{FRAME}/albums/remove_from"
    assert api.last.body == {"album_id": "5", "message_ids": ["10"]}

    api.queue({"data": {}})
    await client.set_default_source_calendar(FRAME, 77)
    assert api.last.path == f"/api/frames/{FRAME}/source_calendars/set_default_for_new_events"
    assert api.last.body == {"source_calendar_id": "77"}

    api.queue({"data": []})
    await client.get_source_calendar_categorizations(FRAME)
    assert api.last.path == f"/api/frames/{FRAME}/source_calendar_categorizations"

    api.queue({"data": []})
    await client.get_recent_invited_emails(FRAME)
    assert api.last.path == f"/api/frames/{FRAME}/calendar_events/recent_invited_emails"


async def test_path_guard_rejects_traversal_and_unsafe_paths(client):
    for bad_path in (
        "/api/frames/../users",
        "/api/frames/123?extra=1",
        "/api/frames/123#frag",
        "/not-api/frames",
        "/api/frames/123\n",
        "/api/",
    ):
        with pytest.raises(ValueError, match="unsafe API path"):
            await client.request("GET", bad_path)

    with pytest.raises(ValueError, match="unsafe API path"):
        await client.get_frame("../evil")


async def test_path_guard_runs_before_auth():
    class ExplodingAuth(Auth):
        async def access_token(self) -> str:
            raise AssertionError("auth should not be called for an unsafe path")

    async with Skylight(ExplodingAuth(), base_url="http://localhost") as client:
        with pytest.raises(ValueError, match="unsafe API path"):
            await client.get_frame("../evil")


async def test_etag_caching_replays_cached_body_on_304(client, api):
    api.queue({"data": [{"id": "1", "type": "color"}]}, headers={"ETag": '"v1"'})
    first = await client.get_colors()
    assert first == {"data": [{"id": "1", "type": "color"}]}
    assert "If-None-Match" not in api.last.headers

    api.queue(None, status=304)
    second = await client.get_colors()
    assert second == {"data": [{"id": "1", "type": "color"}]}
    assert api.last.headers["If-None-Match"] == '"v1"'
    # Mutating the returned object must not corrupt the cached body
    second["data"].append({"id": "mutated"})
    api.queue(None, status=304)
    assert await client.get_colors() == {"data": [{"id": "1", "type": "color"}]}

    # Custom headers bypass cache (never replay stale body on caller's If-None-Match)
    api.queue(None, status=304)
    assert (
        await client.request(
            "GET",
            "/api/colors",
            headers={"If-None-Match": '"v2"'},
            cacheable=True,
        )
        is None
    )
    assert api.last.headers["If-None-Match"] == '"v2"'

    # Overwriting ETag updates cached body
    api.queue({"data": [{"id": "2", "type": "color"}]}, headers={"ETag": '"v2"'})
    assert await client.get_colors() == {"data": [{"id": "2", "type": "color"}]}

    # 200 without ETag invalidates the stale entry
    api.queue({"data": [{"id": "3", "type": "color"}]})
    assert await client.get_colors() == {"data": [{"id": "3", "type": "color"}]}
    api.queue(None, status=304)
    assert await client.get_colors() is None

    # Cache eviction at ETAG_CACHE_MAX_ENTRIES
    from pyskylight.const import ETAG_CACHE_MAX_ENTRIES

    for i in range(ETAG_CACHE_MAX_ENTRIES + 2):
        api.queue(
            {"data": {"type": "frame", "id": str(i), "attributes": {}}}, headers={"ETag": f'"{i}"'}
        )
        await client.get_frame(i)
    assert len(client._etags) == ETAG_CACHE_MAX_ENTRIES

    # Non-JSON 200 raises ApiError and never poisons the cache
    api.queue_raw("{not-json", status=200, headers={"ETag": '"bad"'})
    with pytest.raises(ApiError, match="malformed JSON"):
        await client.get_colors()
    api.queue_raw("plain text", status=200)
    with pytest.raises(ApiError, match="non-JSON text"):
        await client.get_colors()


async def test_transport_errors_are_wrapped_in_skylight_error():
    class FailingSession:
        closed = False

        def request(self, *args, **kwargs):
            raise TimeoutError()

    async with Skylight(
        TokenAuth("t"),
        session=FailingSession(),
        base_url="http://localhost",  # type: ignore[arg-type]
    ) as client:
        with pytest.raises(SkylightError, match="GET /api/colors failed: TimeoutError"):
            await client.get_colors()


async def test_get_messages_page_and_iter_messages(client, api):
    api.queue(
        {
            "data": [{"type": "message", "id": "1", "attributes": {"asset_type": "photo"}}],
            "meta": {"next_page_token": "tok-2", "current_page": 1, "num_pages": 2},
        }
    )
    page = await client.get_messages_page(FRAME, page_token="MESSAGES_START")
    assert [m.id for m in page.messages] == ["1"]
    assert page.next_page_token == "tok-2"
    assert page.current_page == 1
    assert page.num_pages == 2
    assert api.last.query == {"page_token": "MESSAGES_START"}

    # iter_messages walks pages and stops when next_page_token is None
    api.queue(
        {
            "data": [{"type": "message", "id": "1", "attributes": {}}],
            "meta": {"next_page_token": "tok-2"},
        }
    )
    api.queue(
        {
            "data": [{"type": "message", "id": "2", "attributes": {}}],
            "meta": {"next_page_token": None},
        }
    )
    ids = [m.id async for m in client.iter_messages(FRAME, page_token="MESSAGES_START")]
    assert ids == ["1", "2"]
    assert api.requests[-1].query == {"page_token": "tok-2"}

    # max_pages caps pagination
    api.queue(
        {
            "data": [{"type": "message", "id": "10", "attributes": {}}],
            "meta": {"next_page_token": "tok-next"},
        }
    )
    capped = [m.id async for m in client.iter_messages(FRAME, max_pages=1)]
    assert capped == ["10"]

    # Cycle guard stops if server repeats a token
    api.queue(
        {
            "data": [{"type": "message", "id": "20", "attributes": {}}],
            "meta": {"next_page_token": "loop"},
        }
    )
    api.queue(
        {
            "data": [{"type": "message", "id": "21", "attributes": {}}],
            "meta": {"next_page_token": "loop"},
        }
    )
    looped = [m.id async for m in client.iter_messages(FRAME)]
    assert looped == ["20", "21"]

    for bad_max in (0, -1, True, 1.5, float("inf"), "2"):
        with pytest.raises(ValueError, match="max_pages"):
            _ = [m async for m in client.iter_messages(FRAME, max_pages=bad_max)]  # type: ignore[arg-type]
