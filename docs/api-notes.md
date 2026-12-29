# API sources and where they disagree

pyskylight uses information from two separate projects. Each one worked out how the
Skylight API behaves by studying the Skylight app:

| Source | What it is | What it is good for |
|---|---|---|
| [mightybandito/Skylight](https://github.com/mightybandito/Skylight): `docs/openapi/openapi.yaml`, v0.3.0 | An OpenAPI 3.0.3 spec, with recorded requests and responses that have private data removed | **Response formats.** For the resources it covers, it gives attribute names, types, and which values can be null |
| [Local notes gist](https://gist.github.com/dknowles2/b8eab833eb23eb388c3d78999a3565f8) | A hand-written list of endpoints, taken from app traffic and from names in the app's code | **Number of endpoints, and login.** About 150 endpoints in 15 areas, plus the full OAuth login flow and the required headers |

The two sources cover different things, so they work well together. The spec has 12 paths
with full schemas. The gist lists all known endpoints but has almost no schemas.

In this document, "the spec" is the OpenAPI spec and "the gist" is the local notes gist.

## Coverage

The spec documents these 12 paths. All of them only read data, except two:

- `GET /api/frames/{frameId}`
- `GET|POST /api/frames/{frameId}/chores`
- `GET /api/frames/{frameId}/categories`
- `GET /api/frames/{frameId}/devices`
- `GET /api/frames/{frameId}/lists`, `GET .../lists/{listId}`
- `POST /api/frames/{frameId}/task_box/items`
- `GET /api/frames/{frameId}/source_calendars`
- `GET /api/frames/{frameId}/calendar_events`
- `GET /api/frames/{frameId}/rewards`, `GET .../reward_points`

The gist adds everything else:

- users and profiles
- creating, changing, and removing frames
- device alarms and resets
- searching, moving, and completing chores
- reading, changing, and deleting task box items
- calendar accounts and WebCal
- meals
- nudges
- photos and albums
- changing and redeeming rewards
- Sidekick (creates items automatically with AI)
- user access to frames
- the Plus subscription
- utility endpoints

## Where they conflict

**Authentication.** The spec lists two ways to authenticate:
`Authorization: Basic <opaque token>` and `Authorization: Bearer <JWT>`. Its `docs/auth.md`
tells you to use a proxy to copy a token by hand. The gist documents the real login flow.
That flow is OAuth 2.0 authorization code with PKCE, through `/oauth/authorize` and
`/oauth/token`. The email and password go to a login form at `/auth/session`.

*pyskylight follows the gist* and does the full login flow
([`pyskylight/auth.py`](../pyskylight/auth.py)). The `Basic` token in the spec is almost
certainly an old type of token from older recordings. The gist also lists
`POST /api/oauth/legacy_token_exchange`, which supports this idea. If you already have a
token, use `TokenAuth`. It sends any token as a bearer token.

**Creating chores.** The spec documents `POST /api/frames/{frameId}/chores` with a JSON:API
body that contains one resource, and includes a recorded example. The gist lists only
`POST /api/frames/{frameId}/chores/create_multiple`. Both can be correct. The app probably
uses the second endpoint, and the first one still exists.

*pyskylight supports both.* `create_chore()` uses the first endpoint, and `create_chores()`
uses the second.

**Task box.** The spec has only `POST .../task_box/items`. The gist adds `GET`, `PATCH`, and
`DELETE`. pyskylight supports all four. The response type comes from `TaskBoxItemAttributes`
in the spec.

**Headers.** The spec mentions only `Authorization`. The gist shows that the app sends
`User-Agent: SkylightMobile (web)`, `Skylight-Api-Version: 2026-05-01`, and
`Accept: application/json` with every request. pyskylight sends all four headers with every
request. See [`pyskylight/const.py`](../pyskylight/const.py).

**Base URL.** Both sources use the same host. The server in the spec is
`https://app.ourskylight.com`, and its paths include `/api`. The gist gives the base URL as
`https://app.ourskylight.com/api`.

**Spec version.** The README of the spec project says OpenAPI 3.1, but the file says 3.0.3.
This matters only if you use tools that read the spec.

## Schema details worth keeping

Only the spec and its examples record these facts:

- **Each occurrence of a chore has its own id.** `chore.id` is `"<chore_id>-<date>"`. The
  spec says that `chore.attributes.id` is the id of the chore itself, but real responses
  show that this is wrong. See the corrections below.
- **`recurrence_set` contains RRULEs** (rules that say when an event repeats), for example
  `"RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;WKST=SU"`. It is a list, not a string. See below.
- **Colors are `#RRGGBB`.** One recorded example (`get-lists-listid.json`) shows a
  7-character value with no `#`, so do not assume that the `#` is always there.
- **`list.kind`** is `shopping` or `to_do`. **`list_item.status`** is `pending` or
  `completed`. **`chore.status`** can be `pending`, and possibly other values.
- **`GET .../lists/{listId}`** returns the list items in `included` and the sections in
  `meta.sections`. `get_list()` puts both of them in the `SkylightList` that it returns.
- **304 Not Modified** is documented for almost every GET, so the API seems to support
  requests such as "send this only if it changed". pyskylight does not treat a 304 as an
  error. It returns `None` or an empty list. It does not send `If-None-Match` yet.
- **`calendar_events`** requires `date_min` and `date_max`. It also accepts `include`, a
  comma-separated list of `categories,calendar_account,event_notification_setting`.
- **`chores`** accepts `after`, `before`, `include_late`, and `filter=linked_to_profile`.

The spec marks almost every resource with `additionalProperties: true`, which means that the
API can send more fields than the spec lists. Each model keeps all the fields, unchanged, in
`.attributes`.

## Error responses have two formats

No source documents this. It is important because one of the two formats makes no sense
without the field name. If the problem is with the whole request, the API returns a list of
sentences:

```json
{"errors": ["only repeating chores can be skipped"]}
```

If the problem is with specific fields, the API returns an object. The key is the field
name, and the message does not repeat it:

```json
{"errors": {"instance_date": ["must be blank"]}}
{"errors": {"category_id": ["must be blank"]}}
{"errors": {"summary": ["can't be blank"]}}
```

We recorded both formats from 422 responses on a test frame. The status code does not tell
you which format you will get. `PUT .../chores/{id}/completions` and `PUT .../chores/{id}`
return the object. But if you send an invalid `status` to the same completions endpoint, it
returns the list.

`ApiError` converts both formats. `.errors` is always a list of strings, and each string
starts with the field name if there is one. `str(error)` joins the strings with `; `.

## Tested on a real account

We ran every pyskylight call that only reads data (GET) against a real Skylight account.
All 36 calls worked. This test showed errors in both sources:

**Chore ids.** The spec implies that `attributes.id` is the numeric chore id. It is not. It
is the occurrence id again (`"90317769-2026-08-02"`). The id to use in requests is the
`group` attribute. There is also a `series` attribute. `Chore.chore_id` reads `group`.

**`recurrence_set` is a list of RRULE strings**, not one string. In calendar events, `rrule`
is also a list.

**Profile pictures.** `profile_pic_url` from the spec does not exist. Categories return
`profile_picture_urls`, an object with the keys `small`, `medium`, `large`, `xl`, and
`original`.

**`/api/frames/calendar` and `/api/frames/photo` return lists**, not one frame. The resource
type is `approved_viewer_frame`. For this reason, `get_calendar_frames()` and
`get_photo_frames()` have plural names.

**`/chores/all` is not a JSON:API document.** It returns
`{"chores": {...}, "routines": {...}}`. Each of these contains the groups `late`, `today`,
`today_timed`, `any_day`, and `future`. Each group is a separate `{data, included}` document.
The model for this response is `ChoreGroups`.

**"Up for Grabs" chores are only in `/chores/all`.** A chore with `up_for_grabs: true` has no
category, because it belongs to nobody until somebody claims it. `GET /chores` never returned
one. We requested today, today plus late chores, and a full week. None of the results
contained a chore without a category, but `/chores/all` contained eight. `GET /chores` also
rejects `up_for_grabs` and `filter` as query parameters (`422`), so you cannot ask for these
chores. Use `get_all_chores()`, then use `Chore.unassigned` to find them.

**To make a chore up for grabs, you must send two fields together.**
`PUT /api/frames/{id}/chores/{id}` with `{"up_for_grabs": true}` returns `200` and changes
nothing. `{"up_for_grabs": true, "category_id": null}` works. You cannot create a chore that
is already up for grabs. `POST /chores` returns `422 Category is required.` with or without
`up_for_grabs`, and also if you send a null category.

**When you complete a chore, the chore determines whether you must send `category_id`.** We
tested all four cases on a test frame:

| Chore | `category_id` sent | Result |
| --- | --- | --- |
| Assigned | yes | `422` |
| Assigned | no | `200`, `completed_category` set to the chore's own category |
| Up for grabs | yes | `200`, `completed_category` set to that category |
| Up for grabs | no | `422` |

Thus, to complete an up-for-grabs chore, you must say who did it. The field name is
`category_id`. The API rejects `completed_category_id`, `completed_category`, and
`completed_by`.

**`/reward_points` is a plain JSON array** of
`{category_id, current_point_balance, lifetime_points_earned}`. It is not a JSON:API
document, so `RewardPoint` is not an `ApiObject`.

**Three endpoints reject requests if a parameter is missing**, with a 422. Neither source
lists these parameters as required:

| Endpoint | Required | Error |
|---|---|---|
| `calendar_events/countdowns` | `timezone` | `Timezone is required` |
| `nudges` | `after` **and** `before` | `After is required` / `Before is required` |
| `meals/sittings` | `date_min`, `date_max` | `Date min is required` |

pyskylight makes all of these arguments required.

**Relationship names are different between endpoints.** `calendar_events` returns
`categories` (plural, zero or more). `countdowns` returns `category` (singular, one).
`CalendarEvent` has both `category_id` and `category_ids`.

**The API returns many more attributes than either source documents.** Frames have 36
attributes (such as the sleep schedule, slideshow settings, feature bundle, and share token).
Devices have 24 (including the nightlight and sleep sound). Chores have 22, and calendar
events have 23. The models now include all of them.

## Write calls, tested on a test frame

We then tested all endpoints that write data, on a separate frame used only for tests. All 34
calls worked. We deleted every object that we created. These tests showed that the most
important thing we had assumed from the spec was wrong.

**Requests that write data do not use JSON:API.** The spec says that `POST /chores` takes
`{"data": {"type": "chore", "attributes": {...}}}`, and includes a recorded example of this.
The real API ignores the `data` wrapper and does not report it. The request then fails,
because the API cannot find the required fields:

```
POST /lists  {"data": {"type": "list", "attributes": {"label": "x", ...}}}
422 Label can't be blank; Kind can't be blank; Color can't be blank
```

Every create and update request takes a simple object, with all fields at the top level:
`{"label": "x", "kind": "shopping", "color": "#00526D"}`. This is true for categories,
chores, task box items, lists, list items, calendar events, rewards, nudges, and albums. The
example in the spec probably comes from an older version of the API.

**Singular and plural category fields.** `POST /chores` takes `category_id` and rejects
`category_ids`. `POST /chores/create_multiple` does the opposite. "Multiple" here means the
same chore for more than one profile, not a set of different chores. If you send a
`{"chores": [...]}` array, the API returns a 500. Rewards, nudges, and reward points all take
`category_ids`.

**A category is required** for chores, rewards, nudges, and reward points
(`422 Category is required` / `Category ids is required`).

**Completions.** `PUT /chores/{id}/completions` accepts the `status` values `"complete"` and
`"pending"`. It does **not** accept `"completed"` or `"skipped"`. Both fail with
`status is not included in the list`. `instance_date` is required for recurring chores and
rejected for one-time chores. `category_id` is rejected (`must be blank`), except for an
up-for-grabs chore. In that case, it records who claimed the chore.

**`instance_time` is also required if a chore has a time of day.** We tested this on a real
frame. For a recurring chore with `start_time: "06:00"`, the API returns
`422 instance_time can't be blank` if you send only `instance_date`. Send the value of
`start_time` without changes, for example `"06:00"`. A chore can repeat in the morning and in
the evening, and the time identifies which of the two you mean. The occurrence id has the
same difference. Without a time, it is `"<chore_id>-<date>"`. With a time, it is
`"<chore_id>-<date>-<HHMM>"`.

**`apply_to` is not always allowed.** For a one-time chore, `DELETE /chores/{id}` rejects it
with `400 one-time chores should not have a value for apply_to`. For a recurring chore,
`DELETE` requires it. For updates, it is optional. pyskylight does not send it unless you
set it.

**To move a chore, you give the chore next to the new position, not an index.** If `position`
is a number or a string, the API always returns `422 Position is required`, even if you send
it in the query or as form data. The correct value is an object:
`{"position": {"before": <chore_id>}}` or `{"after": ...}`. The error message does not
explain this. You get a more useful message only if `position` is already an object:
``position must include at least one of `before` or `after` ``.

**Field names.** Albums use `title`, not `name`. Nudges use `body` and `deliver_at`, not
`summary` and `start`. Nudges are spoken reminders, and have the fields `voice_kind` and
`audio_url`.

**Create requests do not all return the same thing.** `POST /chores` and most other create
requests return one resource in `data`. `POST /chores/create_multiple` and `POST /rewards`
return a **list**. For these two, pyskylight returns `list[Chore]` and `list[Reward]`.

**Only some colors are valid.** The color must be in the list from `GET /api/colors`. The API
rejects any other value with `Color is invalid`.

## Meals, tested on a test frame

**The name of a recipe is in `summary`.** There is no `title`. `description` is one text field
that contains both the ingredients and the instructions. The app writes it like this:

```
Ingredients:
- Cereal
- Milk

Instructions:
1. Pour milk over cereal and enjoy.
```

The API does not check this format. The resource does not contain a separate list of
ingredients.

**You must send `meal_category_id` to create a recipe.** If it is missing, the API returns
only `422 Unprocessable Entity`, and does not say which field is missing. Most other errors
in this API do name the field. Each frame comes with four categories (Breakfast, Lunch,
Dinner, Snack). We did not find a way to create more.

**`add_to_grocery_list` finishes its work after it responds.** It returns the recipe
immediately, with `meta.auto_creation_intent_id` and a matching `tool_call_id`. The Skylight
server then finds the ingredients in the text, and adds them to the list a few seconds later.
If you read the list immediately after the call, you will not see them. In our test, after
about ten seconds, `- Tortillas / - Ground beef / - Salsa` had become three list items.

**You cannot choose the list.** The ingredients always go to the list that has
`default_grocery_list` set. To test this, we added a second shopping list to a frame and then
added a recipe. All three items went to the default list, and the second list stayed empty.
Do not offer a choice of list in your application, because the choice would have no effect.

## The photo feed, tested on a real account

Skylight calls photos **messages**. `GET /frames/{id}/messages` returns 30 photos per page,
with the newest first. The response includes `meta.current_page` and `meta.num_pages`. The
account we tested had 180 photos on 6 pages.

**You cannot change the page size.** `page` selects a page. The API accepts `per_page` and
`limit` but ignores them. `page[size]`, the JSON:API form, returns a 404. To get the newest
photo, request page 1 and use the first entry.

**The photo URLs expire.** `asset_url` and `thumbnail_url` are signed CloudFront URLs that
expire after about one week. The API creates new URLs each time you read the message. Download
the photo when you need it, and do not store the URL.

Every message we saw had `asset_type: "photo"` and an empty caption. The caption field exists,
but we have not seen it in use. Frames also support video, so there are probably other asset
types. We have no information about them.

## Nudges, tested on a test frame

A nudge is a spoken reminder. The frame reads the `body` aloud at the time in `deliver_at`,
for the profiles in `category_ids`.

**A calendar display does not play nudges.** We sent two nudges for a family member to a real
`15-CAL-2.0`. One had `deliver_at` set to the current time, and the other was two minutes
later. We did not hear either of them, and neither appeared on the frame. However, the API
showed no problem. It created the nudges, created the audio, and included them in the list.

The most likely reason is that only a Skylight Buddy can play nudges. The API says this
clearly for alarms: `422 Device must be a buddy device`. An alarm belongs to a *device*, so
the API can check the type of device. A nudge belongs to the *frame*, so the API does not know
which device must play it, and it accepts the request. If `create_nudge` succeeds, this does
not mean that anybody will hear the nudge.

**The Skylight server creates the audio.** `audio_url` is `null` when you create the nudge.
Within about ten seconds, it contains a signed S3 URL for `nudge_<id>.mp3`. The API creates a
new URL each time you read the nudge, and the URL expires soon. Download the audio when you
need it, and do not store the URL.

**`deliver_at` and `category_ids` are both required**, but the API checks them very little. An
empty list returns `422 Category ids is required`. A `deliver_at` in the past is accepted. We
do not know if the frame plays a nudge when its time has already passed. The API does not show
this. To find out, you must listen to a real frame.

**The default `voice_kind` is `kirk_voice`.** An unknown value returns a
`500 Internal Server Error`, not a validation error. For this reason, you cannot find the valid
values by trying different names. There is also no endpoint that lists the voices, as
`GET /api/colors` does for colors.

**The API does not delete nudges after it delivers them.** The list contains both past and
future nudges.

**`after` and `before` are both required** (`422 After/Before is required`). `before` means
midnight UTC at the start of that date, so it does not include that day. For example, a query
with `before=2026-08-09` does not return a nudge at `2026-08-09T03:01Z`, although that time is
still the evening of the 8th in the time zone of the frame. To include a full day, pass the
next day. We tested only this one case.

## Device settings, tested on real hardware

We tested these settings on a real, activated display. After each change, we read the value
back and then restored the original.

**Display settings belong to the device, not to the frame.** `PUT /api/frames/{id}` accepts
`brightness`, `sleeps_at`, `slideshow_speed`, `show_caption`, and the other settings. It
returns `200`, but changes **none** of them. The same fields work if you send them to
`PUT /api/frames/{frameId}/devices/{deviceId}`. Because the first call fails without an error,
the documentation of `update_frame()` has a warning. Use `update_device()` instead.

**You can change these fields on a device** (we changed and restored each one): `name`,
`brightness`, `nightlight`, `nightlight_brightness`, `sleep_sound_volume`,
`sleeps_at`, `wakes_at`, `slideshow_speed`, `show_caption`, `blur_effect`,
`side_by_side`, `show_heart`.

**`nightlight_color` accepts only some values:** `off`, `red`, `orange`, `yellow`,
`green`, `blue`, `pink`. The API rejects `white`, `warm`, and `purple` with
`422 Nightlight color is not included in the list`. `NightlightColor` contains the valid
values.

**`sleep_mode` accepted only its current value.** We also tried `off`, `nightlight`, `dim`,
`clock_only`, `photo`, and `sleep_sound`. Each one returned **HTTP 500**, not a 422. A server
error can mean that the other modes need a different setting first. Until we know more, do not
try to change this field.

**You cannot rename a frame that has an activated display.** The API returns
`422 Contact help@myskylight.com to rename this device`. Renaming works on a frame that has no
display. For this reason, the earlier write tests did not find the problem.

**Alarms need a Buddy device.** On a calendar display,
`POST /api/frames/{id}/devices/{id}/alarms` returns `422 Device must be a buddy device` for
any body. We tried an empty object, a `time`, and a `name`, and the result was the same. The
API checks the device before it checks the fields. Thus, we have not recorded a valid alarm
body, and `Alarm` has only `attributes`.

Skylight Buddy is a separate product. A `15-CAL-2.0` calendar is not a Buddy. On a device that
is not a Buddy, `GET` and `DELETE` for alarms work, but there are no alarms.

**To identify a Buddy, check that `role == "buddy"`.** A device has no `buddy` attribute, but
it has a `role` attribute, which is `null` on a calendar. This was a guess at first. The
Skylight web app then confirmed it. Its `deviceUtils.isBuddy` function is:

```js
function t(t){return !!t && 'buddy' === t.attributes.role}
```

The app also has `areAllBuddyDevices`, which is true if every device passes this test. If it is
true, the app shows its Buddy screens instead of its calendar screens.

**The nightlight and sleep sound are Buddy features, but the API does not tell you this.** Read
this section before you rely on a `200` from `update_device`. We got these results on a
`15-CAL-2.0`, in one test session:

| Call | Result |
| --- | --- |
| `POST .../devices/{id}/alarms` | `422 Device must be a buddy device` |
| `GET .../devices/{id}` | returns `nightlight`, `nightlight_brightness`, `nightlight_color`, with stored values that are not the defaults |
| `PUT nightlight: true` | `200`, and a second read shows the new value |
| `PUT nightlight_brightness: 33` | `200`, and a second read shows the new value |
| `PUT nightlight_color: "green"` | `200`, and a second read shows the new value |
| `PUT nightlight_color: "purple"` | `422 Nightlight color is not included in the list` |

The device returns these fields. You can change them, the server stores the new values, and it
checks that the color is valid. On the same device, a few minutes apart, the API rejected an
alarm. Everything in the API suggests that these fields work, but they are only for a Buddy:

- The app shows the nightlight switch and its brightness slider in only one place: the Buddy
  sleep screen. The label key is `buddy:label.nightlight`. The Buddy sleep sounds are on the
  same screen, and the screen uses `buddyConstants`.
- `nightlight_color` is **not** in the app's code at all. The app does not read or write it on
  any device.
- Sleep sounds are similar. `buddyConstants.sleepSounds` contains `brown_noise`,
  `ocean_waves`, `rain`, `stream`, and `white_noise`, and the app offers them only on that
  Buddy screen. A calendar returns `sleep_sound: null` with a stored `sleep_sound_volume`.

The API checks for a Buddy when you create an alarm, but not when you change these fields. The
server stores the values for any device. A `200` means that the server stored the value. It does
not mean that the device uses it. If your application offers these settings for every device,
some of them will do nothing. Check `role` first.

**`sleep_mode` is `screen_off` or `dim_clock`**, according to the same `buddyConstants`. The
500 errors above occurred because we guessed the names. `off`, `nightlight`, `dim`,
`clock_only`, `photo`, and `sleep_sound` are all invalid, and we did not try `dim_clock`. We
have not tested these two values on a real device.

**We do know the fields of the alarm body**, from `defaultAlarmAttributes` in the app:
`time` (`"08:30"`), `hour`, `minute`, `enabled`, `volume`, `sound`
(`"marimba"`), `label`, `snoozable`, `rrule`, `fires_on`. We have not tested them, because the
endpoint rejects a device that is not a Buddy before it reads the body. For this reason,
`Alarm` still has only `attributes`.

**The API does not list which of these features a device supports.** Frames have a
`feature_bundle` with `albums`, `chores`, `timers`, `screensaver`, and about twenty more. Each
one is `{"enabled": bool}`. The bundle also has a `bundle_name` (`cal_plus` on a Plus
calendar). Alarms and the nightlight are not in it. Only `role` gives you this information.

**`hardware_model` is on the frame, not on the device, and only when you request one frame.**
`GET /api/frames/{id}` returns `"15-CAL-2.0"`. `GET /api/frames` does not include the field, and
no device attribute contains a model. The app does not use this field to decide which features to
show, so use `role` instead.

**The API sometimes returns a 500.** A request to a working account returned
`500 Internal Server Error` once. We then made thirty more calls to all the endpoints, and none
of them failed. The error was temporary, and no endpoint was broken. Your code should accept an
occasional 500, and should not decide from one error that the account is unavailable.

## Known gaps

**Alarms.** We cannot test alarms without a Buddy, as explained above. We cannot confirm the
schema, because the server rejects the request before it checks the body.

**Actions that are hard to undo.** We chose not to test `reset_device` (factory reset) and
`delete_device` (removes the device from the frame). pyskylight does not have `reset_device`. We
also did not test calls that change the account (`update_user`, `delete_user`, and the
notification settings), because there is no safe way to undo them.
