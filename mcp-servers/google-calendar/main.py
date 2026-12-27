import logging
import base64
import json
import hmac
import os
import time
from typing import Optional
from contextvars import ContextVar

import httpx
import httplib2
import google_auth_httplib2

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.dependencies import get_http_request

import booking
import manage

from google.oauth2 import service_account
from googleapiclient.discovery import build

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("unibot-google-calendar")
SCOPES = ['https://www.googleapis.com/auth/calendar']


# --- Credentials ---

_sa_cache: dict = {}
_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"


_bundle_cache: dict = {"at": 0.0, "data": {}}


_TENANT_KEY_SUFFIX = "_CALENDAR_MCP_API_KEY"
_ADMIN_KEY_NAME = "GOOGLE_CALENDAR_ADMIN_API_KEY"


def _const_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _load_bundle(refresh: bool = False, missing_key: Optional[str] = None) -> dict:
    project, env = os.getenv("GCP_PROJECT"), os.getenv("ENVIRONMENT")
    if not project or not env:
        return {}
    age = time.time() - _bundle_cache["at"]
    if age > 300 or (missing_key and missing_key not in _bundle_cache["data"]) or (refresh and age > 10):
        name = os.getenv("SECRETS_BUNDLE", f"unibot-{env}-secrets")
        try:
            tok = httpx.get(_METADATA, headers={"Metadata-Flavor": "Google"}, timeout=5.0)
            tok.raise_for_status()
            resp = httpx.get(
                f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}/versions/latest:access",
                headers={"Authorization": f"Bearer {tok.json()['access_token']}"}, timeout=10.0)
            resp.raise_for_status()
            _bundle_cache.update(at=time.time(), data=json.loads(base64.b64decode(resp.json()["payload"]["data"])))
        except Exception:
            logger.exception("Could not read secrets bundle")
    return _bundle_cache["data"]


def _load_bundle_secret(key: str, refresh: bool = False) -> Optional[str]:
    """Env var first, then the shared unibot-{env}-secrets bundle in Secret Manager (Cloud Run SA).
    The bundle is cached 5 minutes, so rotating keys needs no redeploy. refresh=True re-reads it now
    (at most once every 10 s)."""
    if os.getenv(key):
        return os.getenv(key)
    return _load_bundle(refresh=refresh, missing_key=key).get(key)


def _booking_api_keys(refresh: bool = False) -> list[str]:
    keys = [
        k.strip()
        for k in (_load_bundle_secret("GOOGLE_CALENDAR_MCP_API_KEYS", refresh=refresh) or "").split(",")
        if k.strip()
    ]
    for source in (_load_bundle(refresh=refresh), os.environ):
        for name, val in source.items():
            if name != _ADMIN_KEY_NAME and name.endswith(_TENANT_KEY_SUFFIX) and isinstance(val, str) and val.strip():
                keys.append(val.strip())
    return keys


def _check_api_key(headers) -> None:
    """Every call needs a per-client key: calendar ids alone are guessable (a primary calendar id is an email).
    A key added to the bundle a moment ago works at once: an unknown key triggers one (rate-limited) re-read."""
    given = headers.get("x-api-key", "")
    for refresh in (False, True):
        allowed = _booking_api_keys(refresh=refresh)
        if not allowed and refresh:
            raise Exception("Server is not configured for booking (no GOOGLE_CALENDAR_MCP_API_KEYS).")
        if given and any(_const_eq(given, k) for k in allowed):
            return
    raise Exception("Unauthorized: missing or invalid X-Api-Key.")


def _check_admin_key(headers) -> Optional[tuple[int, dict]]:
    """Verify X-Api-Key against GOOGLE_CALENDAR_ADMIN_API_KEY (never accepts tenant booking keys)."""
    given = headers.get("x-api-key", "")
    expected = ""
    for refresh in (False, True):
        expected = (_load_bundle_secret(_ADMIN_KEY_NAME, refresh=refresh) or "").strip()
        if expected and given and _const_eq(given, expected):
            return None
    if not expected:
        return 503, {"error": "not_configured", "message": "Management API is not configured."}
    return 401, {"error": "unauthorized", "message": "Missing or invalid X-Api-Key."}


def _server_credentials():
    """Our own service account (key kept in the secrets bundle). Clients only share calendars with its email."""
    if "creds" not in _sa_cache:
        raw = _load_bundle_secret("GOOGLE_CALENDAR_SA_KEY")
        if not raw:
            raise RuntimeError("Server is missing GOOGLE_CALENDAR_SA_KEY.")
        info = json.loads(base64.b64decode(raw))
        _sa_cache["creds"] = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        _sa_cache["secret"] = info["private_key"].encode()  # HMAC key for booking ids, never leaves the server
    return _sa_cache["creds"]


def _build_service(creds):
    # httplib2 is not thread-safe: one Http per call. 10s timeout, retries via execute(num_retries).
    http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=10))
    return build('calendar', 'v3', http=http, cache_discovery=False)


# --- Auth middleware ---

_booker: ContextVar = ContextVar('booker', default=None)
_booking_cfg: ContextVar = ContextVar('booking_cfg', default=None)
VISITOR_HEADER = "x-unibot-user-id"  # sent by unibot when the server has config {"forward_user_identity": true}


def _request_headers():
    try:
        return get_http_request().headers
    except RuntimeError:
        return None


class BookingMiddleware(Middleware):
    """Every call needs the API key (X-Api-Key) and a calendar (X-Calendar-Id) from the agent's MCP settings.
    Our own service account is used. The visitor id (X-Unibot-User-Id) ties each booking to the chat visitor."""

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        headers = _request_headers()
        if headers is None:
            raise Exception("Unauthorized: Missing Request Context.")
        _check_api_key(headers)
        try:
            cfg = booking.parse_config(headers)
        except booking.ConfigError as e:
            raise Exception(f"Calendar setup problem: {e}")
        creds = _server_credentials()
        svc = _build_service(creds)
        cal = booking.GoogleCalendar(svc, cfg.calendar_id, cfg.tz)
        visitor = headers.get(VISITOR_HEADER, "")
        t1 = _booker.set(booking.Booker(cfg, cal, _sa_cache["secret"], visitor=visitor))
        t2 = _booking_cfg.set((cfg, svc, creds.service_account_email))
        try:
            return await call_next(context)
        finally:
            _booker.reset(t1)
            _booking_cfg.reset(t2)


mcp = FastMCP("unibot-google-calendar-server", middleware=[BookingMiddleware()])


# --- Visitor booking tools (booking mode) ---
# Calendar, timezone, slot length, buffer and notice come from server-side config; the bookable hours are
# "Bookable hours" events in the calendar itself (owner edits them in Google Calendar). The model
# only chooses a date/time among the free times we list, and can only change a booking whose id it holds.

@mcp.tool
def get_available_slots(date_from: str = "", date_to: str = "") -> dict:
    """List free consultation times (free times only, nothing else about the calendar).
    date_from/date_to: YYYY-MM-DD, default today..+6 days, max 14 days. Times are in the business timezone
    returned as 'timezone': tell the visitor that timezone and convert if they are elsewhere."""
    return _booker.get().slots(date_from, date_to)


@mcp.tool
def book_slot(date: str, time: str, name: str, contact: str, notes: str = "") -> dict:
    """Book one free slot after the visitor confirmed date, time, timezone, name and contact (email or phone).
    date YYYY-MM-DD and time HH:MM exactly as listed by get_available_slots. Only say it is booked if status is 'booked'.
    Give the visitor the returned booking_id as their booking reference: it is the only way to reschedule
    or cancel, and chat history keeps only your text. To change a booking use reschedule_booking, never book again.
    If status is 'slot_taken', offer the returned alternatives. If 'limit_reached', do not retry."""
    return _booker.get().book(date, time, name, contact, notes)


@mcp.tool
def reschedule_booking(booking_id: str, date: str, time: str) -> dict:
    """Move a booking this visitor made to another free slot (same format as book_slot).
    booking_id is the booking reference given to the visitor when it was booked."""
    return _booker.get().reschedule(booking_id, date, time)


@mcp.tool
def cancel_booking(booking_id: str) -> dict:
    """Cancel a booking this visitor made, using its booking_id."""
    return _booker.get().cancel(booking_id)


@mcp.tool
def my_bookings() -> dict:
    """Read-only: list this visitor's upcoming bookings (booking_id, date, time). Use it to check what really
    happened when a booking, change or cancellation may not have gone through. Never changes anything."""
    return _booker.get().mine()


@mcp.tool
def check_setup(create_hours: bool = False) -> dict:
    """Setup check for operators (disable for the visitor agent): is the calendar shared with the service
    account with write access, is the config valid, and does it have a "Bookable hours" event? With
    create_hours=true and no such event, creates it once (Monday to Friday 10:00-18:00); an existing one is left alone."""
    cfg, svc, email = _booking_cfg.get()
    return booking.check_setup(svc, cfg, email, create_hours=create_hours)


def _manage_service():
    creds = _server_credentials()
    return _build_service(creds), creds.service_account_email


def _manage_sa_email() -> str:
    return _server_credentials().service_account_email


manage.register_routes(mcp, _check_admin_key, _manage_service, _manage_sa_email)

app = mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True)  # stateless: survives redeploys (PR #17)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
