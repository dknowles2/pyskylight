"""Check that each public endpoint method sends exactly one valid request.

These tests find the methods of the client automatically, so they also test new
endpoints. They find mistakes that the tests for one endpoint often miss: an
error in an f-string path, a missing part of a path, or the wrong HTTP method.
"""

import inspect
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, get_args, get_origin

import pytest

from pyskylight import Skylight, TokenAuth

# This response works for all methods. `data` contains one resource, and
# Document.data_list converts it to a list with one item. Thus, it works for
# methods that return a list and for methods that return one object.
GENERIC_PAYLOAD: dict[str, Any] = {
    "data": {"type": "thing", "id": "1", "attributes": {}},
    "meta": {},
    "included": [],
}

# Methods that do not call a specific endpoint.
SKIP = {"close", "request", "upload_media"}

# Arguments that the test cannot find from the method signature.
OVERRIDES: dict[str, dict[str, Any]] = {
    # Requires either before or after. Both are optional keyword arguments.
    "move_chore": {"after": "2"},
}

# Methods whose HTTP method does not match the method name. We tested these
# against the real API.
VERB_EXCEPTIONS = {
    "update_reward_points": "POST",  # POST /reward_points adds points
    "move_list_items_to_section": "PUT",  # PUT .../bulk_update_section
    "update_task_box_item": "PATCH",
    "update_alarm": "PATCH",
    "update_nudge": "PATCH",
    "update_nudge_notification_settings": "PATCH",
    "update_user_profile": "PATCH",
    "update_household_config": "PATCH",
    "update_task_notification_settings": "PATCH",
    "delete_list_items": "DELETE",
    "update_reward": "PATCH",  # PATCH /rewards/{id}
    "set_push_notifications": "PATCH",  # PATCH /user/push_toggler
    "set_marketing_emails": "PATCH",  # PATCH /user/klaviyo_toggler
    "notify_media_upload": "POST",  # POST /messages/uploads
    "update_meal_category": "PATCH",
    "update_meal_recipe": "PATCH",
    "update_device_config": "PATCH",
    "update_sleep_schedule_block": "PATCH",
    "start_device_sleep": "POST",
    "end_device_sleep": "POST",
    "set_device_sleeping": "POST",
    "delete_chores": "POST",
    "delete_messages": "POST",
    "copy_message_to_frames": "POST",
    "update_album": "PATCH",
    "remove_messages_from_album": "POST",
    "set_default_source_calendar": "POST",
}

EXPECTED_METHOD = {
    "get": "GET",
    "create": "POST",
    "update": "PUT",
    "delete": "DELETE",
    "set": "PUT",
    "add": "POST",
    "rename": "PUT",
    "redeem": "POST",
    "unredeem": "POST",
    "move": "POST",
    "complete": "PUT",
    "uncomplete": "PUT",
    "search": "GET",
}


def _value_for(name: str, annotation: Any) -> Any:
    """Return a suitable argument for the name and type of a parameter."""
    origin = get_origin(annotation)
    if origin in (list, Sequence) or annotation in (Sequence, list):
        return ["1"]
    if name == "deliver_at":
        return "2026-01-01T09:00:00Z"
    args = get_args(annotation)
    if args and any(a in (date, datetime) for a in args):
        return "2026-01-01"
    if name.endswith("_ids"):
        return ["1"]
    if name.endswith("_id") or name == "id":
        return "1"
    if name in ("date_min", "date_max", "after", "before", "start"):
        return "2026-01-01"
    if annotation is int or (args and int in args and str not in args):
        return 1
    if annotation is bool:
        return True
    return "x"


def _call_args(func: Any) -> tuple[list[Any], dict[str, Any]]:
    # `from __future__ import annotations` changes annotations to strings.
    # eval_str changes them back to types, so that int parameters get an int and
    # not "x".
    signature = inspect.signature(func, eval_str=True)
    positional: list[Any] = []
    keywords: dict[str, Any] = {}
    for name, param in signature.parameters.items():
        if name == "self" or param.kind is inspect.Parameter.VAR_KEYWORD:
            continue
        if param.default is not inspect.Parameter.empty:
            continue  # optional: use the default
        value = _value_for(name, param.annotation)
        if param.kind is inspect.Parameter.KEYWORD_ONLY:
            keywords[name] = value
        else:
            positional.append(value)
    return positional, keywords


def _endpoint_methods() -> list[str]:
    return sorted(
        name
        for name, member in inspect.getmembers(Skylight, inspect.isfunction)
        if not name.startswith("_") and name not in SKIP and inspect.iscoroutinefunction(member)
    )


ENDPOINTS = _endpoint_methods()


def test_sweep_covers_the_whole_client():
    """Make sure that the tests found the endpoint methods."""
    assert len(ENDPOINTS) > 60, ENDPOINTS


@pytest.mark.parametrize("name", ENDPOINTS)
async def test_endpoint_issues_one_well_formed_request(api, name):
    async with Skylight(TokenAuth("t"), base_url=api.url) as client:
        method = getattr(client, name)
        positional, keywords = _call_args(method)
        keywords.update(OVERRIDES.get(name, {}))
        api.queue(GENERIC_PAYLOAD)
        await method(*positional, **keywords)

    assert len(api.requests) == 1, f"{name} made {len(api.requests)} requests"
    request = api.requests[0]
    assert request.path.startswith("/api/"), request.path
    assert "//" not in request.path, f"{name} built {request.path}"
    assert "None" not in request.path, f"{name} interpolated a None: {request.path}"
    assert "{" not in request.path, f"{name} left an unformatted placeholder: {request.path}"

    verb = VERB_EXCEPTIONS.get(name) or EXPECTED_METHOD.get(name.split("_")[0])
    if verb:
        assert request.method == verb, f"{name} used {request.method}, expected {verb}"


@pytest.mark.parametrize("name", [n for n in ENDPOINTS if n.startswith("get_")])
async def test_get_endpoints_send_no_body(api, name):
    """A GET request must not have a JSON body. A body is probably a copy error."""
    async with Skylight(TokenAuth("t"), base_url=api.url) as client:
        method = getattr(client, name)
        positional, keywords = _call_args(method)
        keywords.update(OVERRIDES.get(name, {}))
        api.queue(GENERIC_PAYLOAD)
        await method(*positional, **keywords)

    request = api.requests[0]
    assert request.method == "GET", f"{name} is a getter but used {request.method}"
    assert request.body is None, f"{name} sent a body on a GET: {request.body}"
