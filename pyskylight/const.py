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

#: Value of the ``User-Agent`` header.
USER_AGENT = "SkylightMobile (web)"

#: Get a new access token this many seconds before the old one expires.
TOKEN_EXPIRY_MARGIN = 60

#: Default time limit for one request, in seconds.
DEFAULT_TIMEOUT = 30
