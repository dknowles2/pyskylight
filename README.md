# pyskylight

An async Python client for the [Skylight](https://www.skylight.com/) API. It
supports calendars, chores, lists, meals, nudges, photos, rewards, and frames.

> [!NOTE]
> **Upcoming merge.** We moved this repository to `skylight-community/pyskylight` and plan to
> merge it with [skylight-community/skylight-api](https://github.com/skylight-community/skylight-api)
> into a single community-maintained client.

> **Unofficial.** Skylight does not endorse this project and has no connection to it.
> We learned how the API works by watching the traffic of the Skylight app. The API can
> change without notice. Use this library only with accounts you own.

## Install

Requires Python 3.12 or later.

```bash
uv add pyskylight
```

```bash
pip install pyskylight
```

Versions show the release date (`YYYY.M.N`), not compatibility. Any release can contain a
breaking change, so pin an exact version and read the
[release notes](https://github.com/skylight-community/pyskylight/releases) before you upgrade.

## Quick start

```python
import asyncio

from pyskylight import PasswordAuth, Skylight


async def main() -> None:
    async with Skylight(PasswordAuth("me@example.com", "hunter2")) as skylight:
        frame = (await skylight.get_frames())[0]

        for chore in await skylight.get_chores(frame.id, after="2025-08-25", before="2025-08-31"):
            print(chore.summary, chore.start, "done" if chore.completed else "todo")

        for family_list in await skylight.get_lists(frame.id):
            print(family_list.label, family_list.kind)


asyncio.run(main())
```

`Skylight` creates its own `aiohttp.ClientSession` and closes it when it is done. You can
also pass in your own session. In that case, you must close it:

```python
async with aiohttp.ClientSession() as session:
    skylight = Skylight(PasswordAuth(email, password, session=session), session=session)
```

## Authentication

Choose the auth class that matches how your app signs in:

| Class | Use when | Refreshes tokens |
|---|---|---|
| `SkylightAuth` | You sign in with email and password, handle emailed codes, and save tokens between runs | Yes (`on_token`) |
| `RefreshTokenAuth` | You already have a saved `Token` (or refresh token) and do not store a password | Yes (`on_token`) |
| `PasswordAuth` | You want a simple email/password login and your account does not ask for an emailed code | Yes |
| `TokenAuth` | You only have a short-lived access token | No |

`SkylightAuth`, `RefreshTokenAuth`, and `PasswordAuth` refresh tokens before they expire,
deduplicate concurrent refreshes on 401/403, and support `await auth.revoke()` to sign out.

### Emailed codes (`SkylightAuth`)

Since November 2026 Skylight can follow a correct password with a six-digit code emailed to
the account. `PasswordAuth` stops there; `SkylightAuth` finishes the sign-in and saves each
new token so it rarely has to ask again:

```python
from pyskylight import LoginChallenge, Skylight, SkylightAuth

auth = SkylightAuth(
    email,
    password,
    device_fingerprint=device_id,  # any stable id; keep it between runs
    token=stored_token,  # from last time, or None
    on_token=store_token,  # called with every new token
)

if auth.token is None:
    result = await auth.start_login()
    if isinstance(result, LoginChallenge):
        await result.submit(input("Code from Skylight's email: "))

skylight = Skylight(auth)
```

Only `start_login()` and `LoginChallenge.resend()` ever cause an email. When a stored token
stops working in the background, requests raise `VerificationRequiredError` instead, and it is
time to call `start_login()` again.

A wrong code raises `InvalidVerificationCodeError` and can be retried on the same challenge.
`ChallengeExpiredError` means Skylight ended the sign-in. `TermsAcceptanceRequiredError` means
it wants its updated terms accepted in a browser first. All of them are subclasses of
`AuthenticationError`.

### Saved tokens (`RefreshTokenAuth`)

If you obtain a `Token` once (for example, through a browser sign-in) and do not want to store
a password, use `RefreshTokenAuth`:

```python
from pyskylight import RefreshTokenAuth, Skylight

auth = RefreshTokenAuth(
    token=stored_token,  # or pass access_token=... and refresh_token=...
    device_fingerprint=device_id,
    on_token=store_token,
)
skylight = Skylight(auth)
```

`RefreshTokenAuth` refreshes the token automatically, and raises `AuthenticationError` if the
refresh token is missing or rejected. For browser-based OAuth PKCE sign-in, pyskylight also
exports `pkce_pair`, `authorize_url`, `extract_code`, `exchange_authorization_code`, and
`exchange_refresh_token`.

### Headless login (`PasswordAuth`) and static tokens (`TokenAuth`)

Skylight uses the OAuth 2.0 authorization code flow with PKCE. The user types an email and
password into a login form on a web page. `PasswordAuth` does all of these steps for you,
without a browser:

1. `GET /oauth/authorize` redirects to `/auth/session/new`. This page contains a CSRF token
   in `<meta name="csrf-token">` and sets a `skylightcloud_session` cookie.
2. `POST /auth/session` sends `authenticity_token`, `email`, and `password`.
3. A second `GET /oauth/authorize`, now logged in, redirects to
   `https://ourskylight.com/welcome?code=...&state=...`.
4. `POST /oauth/token` sends the code and the PKCE `code_verifier`. It returns an access
   token and a refresh token.

pyskylight does not follow the last redirect. It reads the authorization code from the
`Location` header. It keeps the login cookie in a separate cookie jar, so your own session
never receives it.

If you only have an access token, you can skip the login with `TokenAuth`:

```python
from pyskylight import Skylight, TokenAuth

skylight = Skylight(TokenAuth("<access token>"))
```

`TokenAuth` cannot get a new token. If the API rejects the token, `TokenAuth` raises
`AuthenticationError`.

## Common operations

```python
from datetime import UTC, datetime

from pyskylight import ApplyTo, VoiceKind

# Family profiles ("categories" in the API)
categories = await skylight.get_categories(frame_id)

# Chores
chore = await skylight.create_chore(
    frame_id,
    "Take out recycling",
    categories[0].id,  # a chore must belong to a profile
    start="2025-09-01",
    start_time="10:00",
    recurring=True,
    recurrence_set="RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;WKST=SU",
)
await skylight.complete_chore(
    frame_id, chore.chore_id, instance_date="2025-09-01", instance_time="10:00"
)
await skylight.delete_chore(frame_id, chore.chore_id, apply_to=ApplyTo.ALL)  # recurring only

# Lists
grocery = await skylight.get_list(frame_id, list_id)  # includes items and sections
await skylight.create_list_item(frame_id, grocery.id, "Milk")

# Calendar
events = await skylight.get_calendar_events(
    frame_id, date_min="2025-09-01", date_max="2025-09-30", timezone="America/Los_Angeles"
)

# Meals
meal_categories = await skylight.get_meal_categories(frame_id)
recipe = await skylight.create_meal_recipe(frame_id, "Tacos", meal_categories[2].id)
await skylight.create_meal_sitting(frame_id, "2025-09-02", meal_categories[2].id, recipe.id)

# Nudges (Messages)
await skylight.create_nudge(
    frame_id,
    "Time for bed",
    datetime(2025, 9, 1, 20, 0, tzinfo=UTC),  # must be timezone-aware
    voice_kind=VoiceKind.SILENT,
)

# Photos and media uploads
async for photo in skylight.iter_messages(frame_id, max_pages=2):
    print(photo.caption, photo.asset_url)

await skylight.upload_media([frame_id], photo_bytes, "jpg", "image/jpeg", caption="Beach day")
```

The API returns a recurring chore once for each date on which it occurs. `Chore.id`
identifies one occurrence (`"<chore_id>-<date>"`). To update, delete, or complete a chore,
pass `Chore.chore_id` instead. The API calls this attribute `group`.

Some endpoints return data in an unusual format. pyskylight converts it for you:

```python
groups = await skylight.get_all_chores(frame_id)  # ChoreGroups: chores grouped by when they are due
groups.chores["late"], groups.chores["today"], groups.routines["today_timed"]
groups.all  # all chores in one list

balances = await skylight.get_reward_points(frame_id)  # the API returns a plain array
frames = await skylight.get_calendar_frames()  # returns a list, although the path looks singular
```

Some endpoints reject a request if a parameter is missing, even if the parameter looks
optional. pyskylight makes these parameters required: `get_countdowns(frame_id, timezone)`,
`get_nudges(frame_id, after, before)`, `get_nudge_deliveries(frame_id, after, before)`, and
`get_meal_sittings(frame_id, date_min, date_max)`.

Display settings belong to the device, not to the frame. `update_frame()` accepts them but
changes nothing, and it does not report an error. Use `update_device()` instead. For Skylight
Buddy devices, use `start_device_sleep()`, `end_device_sleep()`, or `set_device_sleeping()`
to control sleep mode.

Requests that write data send simple JSON objects, not JSON:API documents. The published
spec does not mention some of the rules for these requests:

- The status of a completed chore is `"complete"`, not `"completed"`.
- You must not send `apply_to` for a one-time chore.
- `complete_chore()` requires `instance_time` for timed chores, and `category_id` for
  up-for-grabs chores.
- `move_chore()` takes the id of the chore before or after the new position, not an index.
- `create_nudge()` requires a timezone-aware `deliver_at` timestamp.

We tested all of this on a real frame. See [docs/api-notes.md](docs/api-notes.md) for the
details.

## Models and unknown fields

Skylight does not publish a schema, so the API can return fields that pyskylight does not
know. Each model keeps the original data, and you can read any field from it:

```python
chore.attributes["a_field_pyskylight_does_not_know_about"]
```

These models have typed fields, which we checked against real responses: `Frame`,
`Category`, `Chore`, `TaskBoxItem`, `SkylightList`, `ListItem`, `Device`, `CalendarEvent`,
`SourceCalendar`, `Reward`, `RewardPoint`, `Nudge`, `NudgeDelivery`, `Message` (photos),
`MessagePage`, `Recipe`, `MealCategory`, `MealSitting`, `User`.

`Alarm` has only an id and `.attributes`, because only a Skylight Buddy has alarms and
we did not have one to test.

Some endpoints return decoded JSON without a model, such as `get_meal_sittings()`, albums,
Plus, and activities.

If pyskylight has no method for an endpoint, you can call the endpoint directly:

```python
data = await skylight.request("GET", f"/api/frames/{frame_id}/month_in_review")
```

`request()` requires a safe `/api/...` path (it raises `ValueError` otherwise). Pass
`cacheable=True` on a `GET` to enable `If-None-Match` ETag caching. pyskylight enables this
automatically on `get_frames()`, `get_frame()`, `get_devices()`, `get_categories()`,
`get_source_calendars()`, `get_avatars()`, and `get_colors()`.

## Errors

| Exception | When |
|---|---|
| `AuthenticationError` | Login failed, or the API rejected the token and pyskylight could not get a new one |
| `NotAuthorizedError` | HTTP 401/403, after one attempt to get a new token |
| `NotFoundError` | HTTP 404 |
| `RateLimitError` | HTTP 429 |
| `ApiError` | Any other unsuccessful status, or a non-JSON 2xx response |
| `SkylightError` | Base class for all errors; also raised on network transport or timeout errors |

On `304 Not Modified`, cached `GET` methods replay the cached response body. For an uncached
`304` or `204 No Content`, methods return `None`, or an empty list if the method normally
returns a list.

## Logging

The `pyskylight.client` logger writes one `DEBUG` message for each request. The message
contains the method, path, status, and duration:

```
DEBUG pyskylight.client: GET /api/frames/5455113/categories -> 200 in 74ms
```

The log does not include request bodies, response bodies, or headers. Bodies contain private
data such as chores and calendar events, and headers contain the access token. This makes the
log safer to paste into a bug report. If a request fails, `ApiError.url` also contains the
URL.

```python
import logging

logging.getLogger("pyskylight").setLevel(logging.DEBUG)
```

## Development

This project uses [uv](https://docs.astral.sh/uv/). This command creates a
virtual environment with the dependency versions from `uv.lock`:

```bash
uv sync
```

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy pyskylight
```

The development tools are in the `dev`
[dependency group](https://peps.python.org/pep-0735/). `uv sync` installs this group by
default, but the published package does not include it.

`uv.lock` is committed, and CI installs exactly those versions (`--frozen`). Thus, a new
release of a dependency cannot break CI. To move to newer versions, run `uv lock --upgrade`.

Install the git hooks once. They run ruff, mypy, and pytest, check that `uv.lock` is up to
date, and stop you from committing credentials:

```bash
uv run pre-commit install
```

To test with a different Python version, run `uv run --python 3.13 pytest`. To build the
package, run `uv build`.

CI does these checks:

- Runs the tests on Python 3.12 and 3.13. Branch coverage must be at least 97%.
- Runs the linters and the pre-commit hooks.
- Builds the package and runs `twine check`.
- Runs the tests with the oldest supported version of aiohttp (`aiohttp==3.9.0`).

## Releasing

CI publishes the package with
[PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/), so the repository does
not store an API token. Set this up once on PyPI (Account → Publishing): owner `skylight-community`,
repository `pyskylight`, workflow `release.yml`, environment `pypi`.

To make a release, open the draft on the GitHub releases page, check the notes and the tag
(`vYYYY.M.N`), and publish it. You do not have to change a version number, because `hatch-vcs`
reads the version from the tag.

The Release Drafter workflow updates the draft after each merge, and once a day to add
Dependabot updates. It lists the merged pull requests, and Claude writes a summary of them.
The next merge replaces manual changes to the draft, so edit it immediately before you
publish.

Versions use [CalVer](https://calver.org/): `YYYY.M.N` is the year, the month (with no leading
zero), and the number of the release in that month, which starts at 0. For example, `2026.12.1`
is the second release of December 2026. The workflow calculates the version, in UTC. If the
draft is from last month, the first daily run of the new month updates it.

Claude uses a subscription token in the `CLAUDE_CODE_OAUTH_TOKEN` repository secret. To
replace the token, run `claude setup-token`. If Claude fails, the draft does not change, and
the next daily run tries again.

If you build from a commit that has no tag, the version is based on the last tag, plus a
`.devN` suffix and a local `+g<sha>` part. PyPI rejects versions with a local part, so you
cannot publish such a build as a release by accident. The workflow also checks that the tag
matches the version of the package. This check fails if the checkout does not include the git
tags.

To test the release process, start the workflow manually (`workflow_dispatch`). It publishes
to TestPyPI by default.

## Sources

The list of endpoints comes from two projects that studied the Skylight API. See
[docs/api-notes.md](docs/api-notes.md) for the differences between them, and for which one
pyskylight follows when they disagree.

## License

Apache-2.0
