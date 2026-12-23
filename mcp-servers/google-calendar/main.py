import datetime
import logging
import base64
import json
import hmac
import os
import time
from contextvars import ContextVar
from typing import Optional

import httpx
import httplib2
import google_auth_httplib2

from fastmcp import FastMCP, Context
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.dependencies import get_http_request
from pydantic import BaseModel

import booking

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("unibot-google-calendar")
SCOPES = ['https://www.googleapis.com/auth/calendar']

_google_service: ContextVar = ContextVar('google_service', default=None)


# --- Response models ---

class CalendarInfo(BaseModel):
    id: str
    summary: str


class EventReminder(BaseModel):
    method: str
    minutes: int


class EventInfo(BaseModel):
    id: str
    summary: str
    start: str
    end: str
    calendar_id: str
    description: str = ""
    attendees: list[str] = []
    reminders: list[EventReminder] = []
    location: str = ""
    status: str = ""
    html_link: str = ""


# --- Helpers ---

def _get_service():
    service = _google_service.get()
    if not service:
        raise RuntimeError("Google Calendar service not initialized.")
    return service


def _parse_event(event: dict, calendar_id: str) -> EventInfo:
    raw_reminders = event.get('reminders', {}).get('overrides', [])
    return EventInfo(
        id=event['id'],
        summary=event.get('summary', ''),
        start=event['start'].get('dateTime', event['start'].get('date', '')),
        end=event['end'].get('dateTime', event['end'].get('date', '')),
        calendar_id=calendar_id,
        description=event.get('description', ''),
        attendees=[a['email'] for a in event.get('attendees', [])],
        reminders=[EventReminder(method=r['method'], minutes=r['minutes']) for r in raw_reminders],
        location=event.get('location', ''),
        status=event.get('status', ''),
        html_link=event.get('htmlLink', ''),
    )


# --- Credentials ---

_sa_cache: dict = {}
_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"


_bundle_cache: dict = {"at": 0.0, "data": {}}


def _load_bundle_secret(key: str) -> Optional[str]:
    """Env var first, then the shared unibot-{env}-secrets bundle in Secret Manager (Cloud Run SA).
    The bundle is cached 5 minutes, so rotating keys needs no redeploy."""
    if os.getenv(key):
        return os.getenv(key)
    project, env = os.getenv("GCP_PROJECT"), os.getenv("ENVIRONMENT")
    if not project or not env:
        return None
    if time.time() - _bundle_cache["at"] > 300 or key not in _bundle_cache["data"]:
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
    return _bundle_cache["data"].get(key)


def _check_api_key(headers) -> None:
    """Booking mode needs a per-client key: calendar ids alone are guessable (a primary calendar id is an email)."""
    allowed = [k.strip() for k in (_load_bundle_secret("GOOGLE_CALENDAR_MCP_API_KEYS") or "").split(",") if k.strip()]
    if not allowed:
        raise Exception("Server is not configured for booking (no GOOGLE_CALENDAR_MCP_API_KEYS).")
    given = headers.get("x-api-key", "")
    if not any(hmac.compare_digest(given, k) for k in allowed):
        raise Exception("Unauthorized: missing or invalid X-Api-Key.")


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

BOOKING_TOOLS = {"get_available_slots", "book_slot", "reschedule_booking", "cancel_booking", "check_setup"}
_booker: ContextVar = ContextVar('booker', default=None)
_booking_cfg: ContextVar = ContextVar('booking_cfg', default=None)


def _request_headers():
    try:
        return get_http_request().headers
    except RuntimeError:
        return None


def _mode(headers) -> str:
    """booking = per-agent calendar config; legacy = caller brings its own service-account key."""
    if headers is None:
        return "all"
    if headers.get("x-calendar-id"):
        return "booking"
    return "legacy" if headers.get("x-service-account-key") else "booking"


class GoogleAuthMiddleware(Middleware):
    """
    booking mode: X-Calendar-Id (+ optional hours headers) set in the agent's MCP settings. Our own
      service account is used; the visitor-facing agent only gets the booking tools.
    legacy mode: caller sends its own Base64 service-account JSON in X-Service-Account-Key.
    """
    async def on_list_tools(self, context: MiddlewareContext, call_next):
        tools = await call_next(context)
        mode = _mode(_request_headers())
        if mode == "all":
            return tools
        return [t for t in tools if (t.name in BOOKING_TOOLS) == (mode == "booking")]

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        headers = _request_headers()
        if headers is None:
            raise Exception("Unauthorized: Missing Request Context.")
        name = context.message.name
        mode = _mode(headers)
        if (name in BOOKING_TOOLS) != (mode == "booking"):
            raise Exception(f"Tool '{name}' is not available for this client.")

        if mode == "booking":
            _check_api_key(headers)
            try:
                cfg = booking.parse_config(headers)
            except booking.ConfigError as e:
                raise Exception(f"Calendar setup problem: {e}")
            creds = _server_credentials()
            svc = _build_service(creds)
            cal = booking.GoogleCalendar(svc, cfg.calendar_id, cfg.tz)
            t1 = _booker.set(booking.Booker(cfg, cal, _sa_cache["secret"]))
            t2 = _booking_cfg.set((cfg, svc, creds.service_account_email))
            try:
                return await call_next(context)
            finally:
                _booker.reset(t1)
                _booking_cfg.reset(t2)

        sa_key_b64 = headers.get("x-service-account-key")
        if not sa_key_b64:
            raise Exception("Unauthorized: Missing X-Service-Account-Key header.")
        try:
            sa_info = json.loads(base64.b64decode(sa_key_b64).decode('utf-8'))
            creds = service_account.Credentials.from_service_account_info(sa_info, scopes=SCOPES)
            token = _google_service.set(_build_service(creds))
        except Exception as e:
            logger.error(f"Failed to parse or authenticate Service Account: {e}")
            raise Exception(f"Unauthorized: Invalid X-Service-Account-Key payload ({e})")
        try:
            return await call_next(context)
        finally:
            _google_service.reset(token)


mcp = FastMCP("unibot-google-calendar-server", middleware=[GoogleAuthMiddleware()])


# --- Visitor booking tools (booking mode) ---
# Calendar, hours, timezone, slot length, buffer and notice come from server-side config. The model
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
    If status is 'slot_taken', offer the returned alternatives."""
    return _booker.get().book(date, time, name, contact, notes)


@mcp.tool
def reschedule_booking(booking_id: str, date: str, time: str) -> dict:
    """Move a booking made in this conversation to another free slot (same format as book_slot).
    booking_id is the booking reference given to the visitor when it was booked."""
    return _booker.get().reschedule(booking_id, date, time)


@mcp.tool
def cancel_booking(booking_id: str) -> dict:
    """Cancel a booking made in this conversation, using its booking_id."""
    return _booker.get().cancel(booking_id)


@mcp.tool
def check_setup() -> dict:
    """Setup check for operators (disable for the visitor agent): is the calendar shared with the service
    account with write access, and is the config valid?"""
    cfg, svc, email = _booking_cfg.get()
    return booking.check_setup(svc, cfg, email)


# --- Calendar tools ---

@mcp.tool
def list_calendars(ctx: Context) -> list[CalendarInfo]:
    """List all calendars the service account has access to."""
    service = _get_service()
    try:
        result = service.calendarList().list().execute()
        return [CalendarInfo(id=c['id'], summary=c.get('summary', '')) for c in result.get('items', [])]
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


@mcp.tool
def create_calendar(ctx: Context, summary: str) -> CalendarInfo:
    """Create a new calendar owned by the service account."""
    service = _get_service()
    try:
        cal = service.calendars().insert(body={'summary': summary}).execute()
        return CalendarInfo(id=cal['id'], summary=cal.get('summary', ''))
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


@mcp.tool
def delete_calendar(ctx: Context, calendar_id: str) -> dict:
    """Permanently delete a calendar owned by the service account."""
    service = _get_service()
    try:
        service.calendars().delete(calendarId=calendar_id).execute()
        return {"deleted": calendar_id}
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


@mcp.tool
def add_calendar(ctx: Context, calendar_id: str) -> CalendarInfo:
    """Subscribe the service account to a calendar that has been shared with it.
    Must be called once after sharing a calendar with this service account."""
    service = _get_service()
    try:
        cal = service.calendarList().insert(body={'id': calendar_id}).execute()
        return CalendarInfo(id=cal['id'], summary=cal.get('summary', ''))
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


# --- Event tools ---

@mcp.tool
def get_event(ctx: Context, event_id: str, calendar_id: str = "primary") -> EventInfo:
    """Get all details of a single event by its ID."""
    service = _get_service()
    try:
        event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
        return _parse_event(event, calendar_id)
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


@mcp.tool
def list_events(
    ctx: Context,
    calendar_id: str = "primary",
    time_min: Optional[str] = None,
    time_max: Optional[str] = None,
    max_results: int = 20,
) -> list[EventInfo]:
    """List events from a calendar. Defaults to past 7 days and next 30 days.
    time_min / time_max are RFC3339 (e.g. 2024-01-01T00:00:00Z)."""
    service = _get_service()
    now = datetime.datetime.now(datetime.UTC)
    if not time_min:
        time_min = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not time_max:
        time_max = (now + datetime.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        result = service.events().list(
            calendarId=calendar_id,
            timeMin=time_min,
            timeMax=time_max,
            maxResults=max_results,
            singleEvents=True,
            orderBy='startTime',
        ).execute()
        return [_parse_event(e, calendar_id) for e in result.get('items', [])]
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


@mcp.tool
def create_event(
    ctx: Context,
    summary: str,
    start_time: str,
    end_time: str,
    description: str = "",
    calendar_id: str = "primary",
) -> EventInfo:
    """Create a new event. Times are RFC3339 (e.g. 2024-05-20T10:00:00Z)."""
    service = _get_service()
    body = {
        'summary': summary,
        'description': description,
        'start': {'dateTime': start_time},
        'end': {'dateTime': end_time},
    }
    try:
        event = service.events().insert(calendarId=calendar_id, body=body).execute()
        return _parse_event(event, calendar_id)
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


@mcp.tool
def update_event(
    ctx: Context,
    event_id: str,
    calendar_id: str = "primary",
    summary: Optional[str] = None,
    description: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    attendees: Optional[list[str]] = None,
    reminder_minutes: Optional[list[int]] = None,
) -> EventInfo:
    """Update an existing event. Only provided fields are changed.
    attendees: list of email addresses to invite.
    reminder_minutes: list of minutes before the event for a popup reminder (e.g. [10, 30])."""
    service = _get_service()
    patch: dict = {}
    if summary is not None:
        patch['summary'] = summary
    if description is not None:
        patch['description'] = description
    if start_time is not None:
        patch['start'] = {'dateTime': start_time}
    if end_time is not None:
        patch['end'] = {'dateTime': end_time}
    if attendees is not None:
        patch['attendees'] = [{'email': e} for e in attendees]
    if reminder_minutes is not None:
        patch['reminders'] = {
            'useDefault': False,
            'overrides': [{'method': 'popup', 'minutes': m} for m in reminder_minutes],
        }
    if not patch:
        raise ValueError("Nothing to update — no fields provided.")

    try:
        event = service.events().patch(
            calendarId=calendar_id, eventId=event_id, body=patch
        ).execute()
        return _parse_event(event, calendar_id)
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


@mcp.tool
def delete_event(ctx: Context, event_id: str, calendar_id: str = "primary") -> dict:
    """Delete an event by its ID."""
    service = _get_service()
    try:
        service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
        return {"deleted": event_id, "calendar_id": calendar_id}
    except HttpError as e:
        raise RuntimeError(f"Google API Error: {e}")


def build_app():
    """Stateless streamable-http at /mcp (survives redeploys, see unibot-mcp-servers PR #17) plus the
    old SSE endpoint at /sse so existing clients keep working."""
    app = mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True)
    sse = mcp.http_app(transport="sse")
    app.router.routes.extend(r for r in sse.routes if getattr(r, "path", "") != "/mcp")
    return app


app = build_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
