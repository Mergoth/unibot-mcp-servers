"""Management REST API for the Google Calendar MCP server.

Pure functions over a Google Calendar v3 `service` plus a FastMCP route registration
helper (`register_routes`). Unit-testable with an in-memory fake service.
"""
from __future__ import annotations

import base64
import logging
import socket
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import booking

logger = logging.getLogger("unibot-google-calendar")

MANAGED_PREFIX = "Managed by Unibot"
MAX_SHARE_EMAILS = 5
VALID_ROLES = ("writer", "owner")
UTC = timezone.utc


class ManageError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- validation & helpers

def open_url(calendar_id: str) -> str:
    cid = base64.urlsafe_b64encode(calendar_id.encode("utf-8")).decode("ascii").rstrip("=")
    return f"https://calendar.google.com/calendar/u/0?cid={cid}"


def validate_email(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ManageError(400, "invalid_email", "Email must be a string.")
    email = raw.strip()
    if (
        not email
        or len(email) > 254
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in email)
        or email.count("@") != 1
    ):
        raise ManageError(400, "invalid_email", f"Invalid email address: '{raw}'.")
    local, domain = email.split("@")
    if not local or not domain or "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise ManageError(400, "invalid_email", f"Invalid email address: '{raw}'.")
    return email


def validate_timezone(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ManageError(400, "invalid_timezone", "Timezone is required.")
    tz = raw.strip()
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise ManageError(400, "invalid_timezone", f"Unknown timezone '{tz}'.")
    return tz


def validate_name(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ManageError(400, "invalid_name", "Calendar name is required.")
    return booking.sanitize_text(raw, 200) or raw.strip()[:200]


def _run(request, num_retries: int = 3):
    from googleapiclient.errors import HttpError
    import httplib2

    try:
        return request.execute(num_retries=num_retries)
    except HttpError as e:
        raise ManageError(502, "google_error", f"Google Calendar API error ({e.resp.status}).")
    except (socket.timeout, TimeoutError, OSError, httplib2.HttpLib2Error) as e:
        raise ManageError(502, "google_unavailable", f"Google Calendar did not answer ({type(e).__name__}).")


def _get_calendar_entry(service, calendar_id: str) -> Optional[dict]:
    """Read calendarList entry, subscribing first if 404 (shared calendars start unsubscribed).
    Returns None when the calendar is not found or not shared."""
    from googleapiclient.errors import HttpError
    import httplib2

    try:
        return service.calendarList().get(calendarId=calendar_id).execute(num_retries=2)
    except HttpError as e:
        if e.resp.status == 404:
            try:
                return service.calendarList().insert(body={"id": calendar_id}).execute(num_retries=2)
            except (HttpError, socket.timeout, TimeoutError, OSError, httplib2.HttpLib2Error):
                return None
        return None
    except (socket.timeout, TimeoutError, OSError, httplib2.HttpLib2Error):
        return None


def _require_owner(service, calendar_id: str) -> dict:
    cal = _get_calendar_entry(service, calendar_id)
    if not cal or cal.get("accessRole") != "owner":
        raise ManageError(409, "not_managed", "Calendar is not owned by the service account.")
    return cal


def _list_acl_items(service, calendar_id: str) -> list[dict]:
    items: list[dict] = []
    token = None
    while True:
        res = _run(service.acl().list(calendarId=calendar_id, pageToken=token))
        items.extend(res.get("items", []))
        token = res.get("nextPageToken")
        if not token:
            return items


def _format_access(items: list[dict]) -> list[dict]:
    out = []
    for item in items:
        scope = item.get("scope") or {}
        val = scope.get("value")
        if val:
            out.append({"email": val, "role": item.get("role", "")})
    return out


def _list_access(service, calendar_id: str) -> list[dict]:
    return _format_access(_list_acl_items(service, calendar_id))


def _grant_access(service, calendar_id: str, email: str, role: str) -> str:
    """Insert ACL rule with sendNotifications=True. If role='owner' is refused (400/403), retry as 'writer'."""
    from googleapiclient.errors import HttpError
    import httplib2

    def _insert(r: str) -> dict:
        return service.acl().insert(
            calendarId=calendar_id,
            sendNotifications=True,
            body={"role": r, "scope": {"type": "user", "value": email}},
        ).execute(num_retries=3)

    try:
        res = _insert(role)
        return res.get("role", role)
    except HttpError as e:
        if role == "owner" and e.resp.status in (400, 403):
            try:
                res = _insert("writer")
                return res.get("role", "writer")
            except HttpError as e2:
                raise ManageError(502, "google_error", f"Google Calendar API error ({e2.resp.status}).")
            except (socket.timeout, TimeoutError, OSError, httplib2.HttpLib2Error) as e2:
                raise ManageError(502, "google_unavailable", f"Google Calendar did not answer ({type(e2).__name__}).")
        raise ManageError(502, "google_error", f"Google Calendar API error ({e.resp.status}).")
    except (socket.timeout, TimeoutError, OSError, httplib2.HttpLib2Error) as e:
        raise ManageError(502, "google_unavailable", f"Google Calendar did not answer ({type(e).__name__}).")


# --------------------------------------------------------------------------- pure operations

def create_calendar(
    service,
    sa_email: str,
    name: Any,
    tz_name: Any,
    share_with: Any,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    clean_name = validate_name(name)
    clean_tz = validate_timezone(tz_name)
    if share_with is None:
        raw_emails: list[Any] = []
    elif isinstance(share_with, list):
        raw_emails = share_with
    else:
        raise ManageError(400, "invalid_share_with", "share_with must be a list of email addresses.")
    if len(raw_emails) > MAX_SHARE_EMAILS:
        raise ManageError(400, "too_many_emails", f"At most {MAX_SHARE_EMAILS} emails may be shared.")
    emails = [validate_email(e) for e in raw_emails]

    created = _run(service.calendars().insert(body={
        "summary": clean_name,
        "timeZone": clean_tz,
        "description": f"{MANAGED_PREFIX} booking calendar.",
    }))
    calendar_id = created["id"]

    shared = []
    seen: set[str] = set()
    for email in emails:
        cf = email.casefold()
        if cf in seen:
            continue
        seen.add(cf)
        granted_role = _grant_access(service, calendar_id, email, "owner")
        shared.append({"email": email, "role": granted_role})

    cfg = booking.Config(calendar_id=calendar_id, tz_name=clean_tz)
    setup = booking.check_setup(service, cfg, sa_email, create_hours=True, clock=clock)

    return {
        "calendar_id": calendar_id,
        "name": created.get("summary", clean_name),
        "timezone": created.get("timeZone", clean_tz),
        "open_url": open_url(calendar_id),
        "service_account": sa_email,
        "shared": shared,
        "checks": setup["checks"],
    }


def get_calendar(
    service,
    sa_email: str,
    calendar_id: str,
    tz_param: Optional[str] = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    validated_tz = validate_timezone(tz_param) if tz_param else None
    cal = _get_calendar_entry(service, calendar_id)
    role = (cal.get("accessRole") or None) if cal else None
    managed = role == "owner"
    name = (cal.get("summary") or None) if cal else None
    cal_tz = (cal.get("timeZone") or None) if cal else None

    check_tz = validated_tz
    if not check_tz and cal_tz:
        try:
            ZoneInfo(cal_tz)
            check_tz = cal_tz
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            check_tz = None
    check_tz = check_tz or "Europe/Madrid"

    access: Optional[list[dict]] = None
    if managed:
        try:
            access = _list_access(service, calendar_id)
        except ManageError:
            access = None

    cfg = booking.Config(calendar_id=calendar_id, tz_name=check_tz)
    setup = booking.check_setup(service, cfg, sa_email, create_hours=False, clock=clock)

    return {
        "calendar_id": calendar_id,
        "name": name,
        "timezone": validated_tz or cal_tz,
        "role": role,
        "managed": managed,
        "open_url": open_url(calendar_id),
        "access": access,
        "checks": setup["checks"],
    }


def add_access(service, calendar_id: str, email: Any, role: Any) -> dict:
    clean_email = validate_email(email)
    if role not in VALID_ROLES:
        raise ManageError(400, "invalid_role", "role must be 'writer' or 'owner'.")
    _require_owner(service, calendar_id)
    _grant_access(service, calendar_id, clean_email, role)
    return {"access": _list_access(service, calendar_id)}


def remove_access(service, sa_email: str, calendar_id: str, email: Any) -> dict:
    clean_email = validate_email(email)
    _require_owner(service, calendar_id)
    if clean_email.casefold() in (sa_email.casefold(), calendar_id.casefold()):
        raise ManageError(409, "protected", "Cannot remove the service account or calendar's own access.")
    items = _list_acl_items(service, calendar_id)
    match = next(
        (i for i in items if (i.get("scope") or {}).get("value", "").casefold() == clean_email.casefold()),
        None,
    )
    if not match:
        raise ManageError(404, "not_found", f"No access entry for {clean_email}.")
    rule_id = match.get("id") or f"user:{clean_email}"
    _run(service.acl().delete(calendarId=calendar_id, ruleId=rule_id))
    return {"access": _list_access(service, calendar_id)}


def delete_managed_calendar(service, calendar_id: str) -> None:
    _require_owner(service, calendar_id)
    meta = _run(service.calendars().get(calendarId=calendar_id))
    desc = meta.get("description") or ""
    if not desc.startswith(MANAGED_PREFIX):
        raise ManageError(409, "not_managed", f"Calendar description must start with '{MANAGED_PREFIX}'.")
    _run(service.calendars().delete(calendarId=calendar_id))


# --------------------------------------------------------------------------- FastMCP routes

def _json_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status)


def register_routes(
    mcp,
    check_admin: Callable[[Any], Optional[tuple[int, dict]]],
    get_service: Callable[[], tuple[Any, str]],
    get_sa_email: Callable[[], str],
) -> None:
    """Wire /manage/* REST routes onto a FastMCP instance."""

    def _auth(request: Request) -> Optional[JSONResponse]:
        err = check_admin(request.headers)
        if err is not None:
            return JSONResponse(err[1], status_code=err[0])
        return None

    async def _read_json(request: Request) -> tuple[Optional[dict], Optional[JSONResponse]]:
        try:
            body = await request.json()
        except Exception:
            return None, _json_error(400, "invalid_json", "Request body must be valid JSON.")
        if not isinstance(body, dict):
            return None, _json_error(400, "invalid_json", "Request body must be a JSON object.")
        return body, None

    @mcp.custom_route("/manage/info", methods=["GET"])
    async def manage_info(request: Request) -> Response:
        if (denied := _auth(request)) is not None:
            return denied
        try:
            return JSONResponse({"service_account": get_sa_email()})
        except RuntimeError:
            return _json_error(503, "not_configured", "Service account is not configured.")

    @mcp.custom_route("/manage/calendars", methods=["POST"])
    async def manage_create_calendar(request: Request) -> Response:
        if (denied := _auth(request)) is not None:
            return denied
        body, err = await _read_json(request)
        if err is not None:
            return err
        try:
            # Validate inputs before acquiring Google service so bad input makes no Google call.
            validate_name(body.get("name"))
            validate_timezone(body.get("timezone"))
            raw_share = body.get("share_with", [])
            if raw_share is not None:
                if not isinstance(raw_share, list):
                    raise ManageError(400, "invalid_share_with", "share_with must be a list of email addresses.")
                if len(raw_share) > MAX_SHARE_EMAILS:
                    raise ManageError(400, "too_many_emails", f"At most {MAX_SHARE_EMAILS} emails may be shared.")
                for e in raw_share:
                    validate_email(e)
            svc, sa_email = get_service()
            result = await run_in_threadpool(create_calendar, svc, sa_email, body.get("name"), body.get("timezone"), raw_share)
            return JSONResponse(result, status_code=201)
        except ManageError as e:
            return _json_error(e.status, e.code, e.message)
        except RuntimeError:
            return _json_error(503, "not_configured", "Service account is not configured.")

    @mcp.custom_route("/manage/calendars/{calendar_id}", methods=["GET"])
    async def manage_get_calendar(request: Request) -> Response:
        if (denied := _auth(request)) is not None:
            return denied
        calendar_id = request.path_params["calendar_id"]
        tz_param = request.query_params.get("timezone") or None
        try:
            if tz_param:
                validate_timezone(tz_param)
            svc, sa_email = get_service()
            result = await run_in_threadpool(get_calendar, svc, sa_email, calendar_id, tz_param)
            return JSONResponse(result)
        except ManageError as e:
            return _json_error(e.status, e.code, e.message)
        except RuntimeError:
            return _json_error(503, "not_configured", "Service account is not configured.")

    @mcp.custom_route("/manage/calendars/{calendar_id}/access", methods=["POST"])
    async def manage_add_access(request: Request) -> Response:
        if (denied := _auth(request)) is not None:
            return denied
        body, err = await _read_json(request)
        if err is not None:
            return err
        calendar_id = request.path_params["calendar_id"]
        try:
            validate_email(body.get("email"))
            if body.get("role") not in VALID_ROLES:
                raise ManageError(400, "invalid_role", "role must be 'writer' or 'owner'.")
            svc, _ = get_service()
            result = await run_in_threadpool(add_access, svc, calendar_id, body.get("email"), body.get("role"))
            return JSONResponse(result)
        except ManageError as e:
            return _json_error(e.status, e.code, e.message)
        except RuntimeError:
            return _json_error(503, "not_configured", "Service account is not configured.")

    @mcp.custom_route("/manage/calendars/{calendar_id}/access/{email}", methods=["DELETE"])
    async def manage_remove_access(request: Request) -> Response:
        if (denied := _auth(request)) is not None:
            return denied
        calendar_id = request.path_params["calendar_id"]
        email = request.path_params["email"]
        try:
            validate_email(email)
            svc, sa_email = get_service()
            result = await run_in_threadpool(remove_access, svc, sa_email, calendar_id, email)
            return JSONResponse(result)
        except ManageError as e:
            return _json_error(e.status, e.code, e.message)
        except RuntimeError:
            return _json_error(503, "not_configured", "Service account is not configured.")

    @mcp.custom_route("/manage/calendars/{calendar_id}", methods=["DELETE"])
    async def manage_remove_calendar(request: Request) -> Response:
        if (denied := _auth(request)) is not None:
            return denied
        calendar_id = request.path_params["calendar_id"]
        try:
            svc, _ = get_service()
            await run_in_threadpool(delete_managed_calendar, svc, calendar_id)
            return Response(status_code=204)
        except ManageError as e:
            return _json_error(e.status, e.code, e.message)
        except RuntimeError:
            return _json_error(503, "not_configured", "Service account is not configured.")
