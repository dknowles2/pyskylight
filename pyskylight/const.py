"""Constants for the Skylight API."""

from __future__ import annotations

#: Base URL of the Skylight website and API.
BASE_URL = "https://app.ourskylight.com"

#: Start of the path of every API endpoint.
API_PREFIX = "/api"

#: OAuth client id of the Skylight mobile and web app.
CLIENT_ID = "skylight-mobile"

#: Redirect URL that Skylight accepts for :data:`CLIENT_ID`. This is *not* the API
#: host. The client detects the redirect but does not follow it.
REDIRECT_URI = "https://ourskylight.com/welcome"

#: OAuth scope that the Skylight app requests.
SCOPE = "everything"

#: Value of the ``Skylight-Api-Version`` header.
API_VERSION = "2026-05-01"

#: Value of the ``Skylight-Api-Version`` header required for Messages (nudges)
#: delivery. Requests without this version are accepted (200) but never render.
NUDGE_API_VERSION = "2026-12-14"

#: Origin and Referer headers sent by the Skylight web app on Messages routes.
WEB_ORIGIN = "https://ourskylight.com"
WEB_REFERER = "https://ourskylight.com/"

#: Value of the ``User-Agent`` header.
USER_AGENT = "SkylightMobile (web)"

#: The browser :class:`~pyskylight.auth.SkylightAuth` presents as on the sign-in
#: pages, which are the web app's. API calls keep :data:`USER_AGENT`.
LOGIN_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

#: Get a new access token this many seconds before the old one expires.
TOKEN_EXPIRY_MARGIN = 60

#: Default time limit for one request, in seconds.
DEFAULT_TIMEOUT = 30

#: Default time limit for S3 media uploads, in seconds.
UPLOAD_TIMEOUT = 300

#: Maximum number of ETag cache entries kept per client instance.
ETAG_CACHE_MAX_ENTRIES = 64
