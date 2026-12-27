"""Visitor booking logic for the Google Calendar MCP server.

Pure logic + a thin Google I/O wrapper. No FastMCP imports here so it is easy to unit test
with an in-memory fake calendar (see tests/test_booking.py).

Design rules:
- The model never sees or picks the calendar: it comes from per-agent config (HTTP headers).
- Availability returns free times only. No titles, attendees or details of existing events.
- A booking id is the Google event id, derived with a server-side HMAC over the visitor identity
  too: unguessable, and the same visitor retrying the same request gets the same id (idempotent).
  Someone who types another person's name/email/phone gets a different id, so nothing leaks.
- Only events carrying our private marker AND the caller's visitor hash can be changed. Anything
  else answers exactly like "no such booking".
- Caps (per visitor, and total upcoming) stop one visitor or a bot from filling the calendar. The
  limit answers never mention other people or contacts.
- Bookable hours live in the client's Google Calendar, not in config: recurring (or single) events titled
  "Bookable hours" mark when visitors may book. The owner edits them in Google Calendar; the next message
  sees the change. Offered times = inside those events, minus all other events. No such event = no times.
- Visitor text is sanitised to plain text. No attendees are added (service accounts cannot
  invite people without domain-wide delegation).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import socket
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MARKER = "unibot_booking"
VISITOR_KEY = "unibot_visitor"
HOURS_TITLE = "Bookable hours"
MAX_RANGE_DAYS = 14
UTC = timezone.utc


class ConfigError(ValueError):
    pass


class CalendarUnavailable(Exception):
    """Google could not be reached / kept failing after retries."""


class NotFound(Exception):
    pass


class AlreadyExists(Exception):
    pass


# --------------------------------------------------------------------------- config

@dataclass(frozen=True)
class Config:
    calendar_id: str
    tz_name: str = "Europe/Madrid"
    slot_minutes: int = 30
    buffer_minutes: int = 15
    notice_hours: float = 12
    max_days_ahead: int = 60
    max_per_visitor: int = 2
    max_upcoming: int = 30
    title: str = "Consultation"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)


def parse_config(headers: Mapping[str, str]) -> Config:
    """Build the per-client config from request headers (set in the agent's MCP settings)."""
    h = {k.lower(): v.strip() for k, v in headers.items()}
    calendar_id = h.get("x-calendar-id", "")
    if not calendar_id:
        raise ConfigError("Calendar is not configured for this agent (missing X-Calendar-Id).")

    def num(name: str, default, cast, lo, hi):
        raw = h.get(name)
        if raw in (None, ""):
            return default
        try:
            v = cast(raw)
        except ValueError:
            raise ConfigError(f"{name} must be a number, got '{raw}'.")
        if not lo <= v <= hi:
            raise ConfigError(f"{name} must be between {lo} and {hi}.")
        return v

    tz_name = h.get("x-timezone") or "Europe/Madrid"
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"Unknown timezone '{tz_name}'. Use an IANA name like Europe/Madrid.")
    return Config(
        calendar_id=calendar_id,
        tz_name=tz_name,
        slot_minutes=num("x-slot-minutes", 30, int, 5, 480),
        buffer_minutes=num("x-buffer-minutes", 15, int, 0, 240),
        notice_hours=num("x-min-notice-hours", 12, float, 0, 24 * 60),
        max_days_ahead=num("x-max-days-ahead", 60, int, 1, 365),
        max_per_visitor=num("x-max-bookings-per-visitor", 2, int, 1, 20),
        max_upcoming=num("x-max-upcoming-bookings", 30, int, 1, 500),
        title=sanitize_text(h.get("x-event-title") or "Consultation", 60) or "Consultation",
    )


# --------------------------------------------------------------------------- text

# Same rules as mcp-servers/save-lead (kept in sync by hand, that image has no shared code).
_SCRIPT_BLOCK = re.compile(r"<\s*(script|style)\b.*?<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"</?[a-zA-Z!][^>]*>?")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_JS_URL = re.compile(r"(?i)\b(?:javascript|vbscript|data)\s*:")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def sanitize_text(value: Any, max_len: int = 300) -> str:
    """Plain text only: no markup, scripts or control chars. Google renders descriptions as HTML."""
    if value is None:
        return ""
    text = str(value)
    for _ in range(5):
        stripped = _JS_URL.sub("", _TAG.sub("", _SCRIPT_BLOCK.sub("", text)))
        if stripped == text:
            break
        text = stripped
    text = re.sub(r"\s+", " ", _CONTROL.sub("", text)).replace("<", "").replace(">", "")
    return text.strip()[:max_len].strip()


def is_valid_contact(contact: str) -> bool:
    if _EMAIL.match(contact):
        return True
    if not contact or any(c not in "0123456789 -()+" for c in contact):
        return False
    return sum(c.isdigit() for c in contact) >= 7 and (contact.count("+") == 0 or (contact.count("+") == 1 and contact.startswith("+")))


# --------------------------------------------------------------------------- slots

@dataclass(frozen=True)
class Busy:
    id: str
    start: datetime
    end: datetime
    created: datetime


def _local(cfg: Config, d: date, t: time) -> Optional[datetime]:
    """Aware datetime for a local wall-clock time; None if it does not exist (DST gap)."""
    naive = datetime.combine(d, t)
    aware = naive.replace(tzinfo=cfg.tz)
    return aware if aware.astimezone(UTC).astimezone(cfg.tz).replace(tzinfo=None) == naive else None


Window = tuple  # (start, end) aware datetimes: when visitors may book


def grid_slots(cfg: Config, d: date, windows: list) -> list[datetime]:
    """All slot starts on local day d inside the bookable-hours windows (aware, in the config timezone).
    Slots step by real time from each window start, so daylight saving changes inside a window stay correct."""
    step = timedelta(minutes=cfg.slot_minutes)
    out: dict = {}  # keyed by local wall-clock time: on the autumn clock change 02:30 happens twice, offer it once
    for ws, we in windows:
        s = ws.astimezone(UTC)
        while s + step <= we:
            loc = s.astimezone(cfg.tz)
            if loc.date() == d and loc.replace(tzinfo=None) not in out:
                out[loc.replace(tzinfo=None)] = loc
            s += step
    return [out[k] for k in sorted(out)]


def is_free(cfg: Config, start: datetime, busy: list[Busy], now: datetime) -> bool:
    end = start + timedelta(minutes=cfg.slot_minutes)
    if start < now + timedelta(hours=cfg.notice_hours) or start > now + timedelta(days=cfg.max_days_ahead):
        return False
    lo, hi = start - timedelta(minutes=cfg.buffer_minutes), end + timedelta(minutes=cfg.buffer_minutes)
    return not any(b.start < hi and b.end > lo for b in busy)


def free_slots(cfg: Config, d: date, windows: list, busy: list[Busy], now: datetime) -> list[datetime]:
    return [s for s in grid_slots(cfg, d, windows) if is_free(cfg, s, busy, now)]


def day_window(cfg: Config, d: date, days: int = 1) -> tuple[datetime, datetime]:
    """UTC window covering `days` local days from d, padded by the buffer."""
    lo = datetime.combine(d, time(0, 0)).replace(tzinfo=cfg.tz)
    hi = datetime.combine(d + timedelta(days=days), time(0, 0)).replace(tzinfo=cfg.tz)
    pad = timedelta(minutes=cfg.buffer_minutes + cfg.slot_minutes)
    return (lo - pad).astimezone(UTC), (hi + pad).astimezone(UTC)


def fmt_slot_day(cfg: Config, d: date, starts: list[datetime]) -> dict:
    return {"date": d.isoformat(), "weekday": d.strftime("%A"), "times": [s.strftime("%H:%M") for s in starts]}


# --------------------------------------------------------------------------- ids

def make_event_id(secret: bytes, calendar_id: str, start: datetime, name: str, contact: str, visitor: str) -> str:
    """Deterministic, unguessable Google event id (base32hex, lowercase, 16 chars = 80 bits).
    Short on purpose: the agent shows it to the visitor as their booking reference. The visitor
    identity is part of it, so another visitor repeating the same details gets a different id."""
    msg = "|".join([calendar_id, start.astimezone(UTC).isoformat(), name.lower(), contact.lower(), visitor]).encode()
    digest = hmac.new(secret, msg, hashlib.sha256).digest()
    return base64.b32hexencode(digest).decode().lower().rstrip("=")[:16]


def visitor_hash(secret: bytes, calendar_id: str, visitor: str) -> str:
    """Stored on the event instead of the raw visitor id: ties a booking to the visitor who made it."""
    return hmac.new(secret, f"visitor|{calendar_id}|{visitor}".encode(), hashlib.sha256).hexdigest()[:24]


# --------------------------------------------------------------------------- hours events

@dataclass(frozen=True)
class Schedule:
    windows: list  # bookable-hours windows, aware (start, end)
    busy: list     # everything else


def is_hours_event(e: dict) -> bool:
    """A timed, live "Bookable hours" event that is not one of our bookings. Title match ignores case and spaces."""
    return (e.get("status") != "cancelled" and "dateTime" in e.get("start", {})
            and (e.get("summary") or "").strip().casefold() == HOURS_TITLE.casefold()
            and e.get("extendedProperties", {}).get("private", {}).get(MARKER) != "1")


def schedule_from_events(events: list, tz: ZoneInfo, ignore_id: str = "") -> Schedule:
    windows, busy = [], []
    for e in events:
        if e.get("status") == "cancelled":
            continue
        if is_hours_event(e):
            windows.append((_parse_dt(e["start"]["dateTime"], tz), _parse_dt(e["end"]["dateTime"], tz)))
        elif e.get("transparency") != "transparent" and e["id"] != ignore_id:
            busy.append(Busy(e["id"], _parse_dt(e["start"].get("dateTime") or e["start"]["date"], tz),
                             _parse_dt(e["end"].get("dateTime") or e["end"]["date"], tz),
                             _parse_dt(e.get("created", "1970-01-01T00:00:00Z"), tz)))
    return Schedule(windows, busy)


# --------------------------------------------------------------------------- Google I/O

def _parse_dt(value: str, tz: ZoneInfo) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC) if "T" in value \
        else datetime.combine(date.fromisoformat(value), time(0, 0)).replace(tzinfo=tz).astimezone(UTC)


class GoogleCalendar:
    """Thin wrapper around the Calendar v3 `events` resource for one calendar."""

    def __init__(self, service, calendar_id: str, tz: ZoneInfo):
        self.svc, self.cid, self.tz = service, calendar_id, tz

    def _run(self, request):
        from googleapiclient.errors import HttpError
        import httplib2
        try:
            return request.execute(num_retries=3)
        except HttpError as e:
            code = e.resp.status
            if code in (404, 410):
                raise NotFound(str(code))
            if code == 409:
                raise AlreadyExists()
            if code in (401, 403, 400):
                raise CalendarUnavailable(f"Google refused the request ({code}): check calendar sharing/permissions.")
            raise CalendarUnavailable(f"Google Calendar error {code}.")
        except (socket.timeout, TimeoutError, OSError, httplib2.HttpLib2Error) as e:
            raise CalendarUnavailable(f"Google Calendar did not answer ({type(e).__name__}).")

    def schedule(self, tmin: datetime, tmax: datetime, ignore_id: str = "") -> "Schedule":
        """Bookable-hours windows and busy events in [tmin, tmax] from ONE read of the calendar."""
        events, token = [], None
        while True:
            res = self._run(self.svc.events().list(
                calendarId=self.cid, timeMin=tmin.isoformat(), timeMax=tmax.isoformat(), singleEvents=True,
                showDeleted=False, maxResults=250, pageToken=token,
                fields="nextPageToken,items(id,status,summary,transparency,start,end,created,extendedProperties)"))
            events += res.get("items", [])
            token = res.get("nextPageToken")
            if not token:
                return schedule_from_events(events, self.tz, ignore_id)

    def busy(self, tmin: datetime, tmax: datetime, ignore_id: str = "") -> list[Busy]:
        return self.schedule(tmin, tmax, ignore_id).busy

    def has_hours(self, tmin: datetime) -> bool:
        """Is there any current or future bookable-hours event (recurring or single)? Cheap yes/no."""
        res = self._run(self.svc.events().list(
            calendarId=self.cid, timeMin=tmin.isoformat(), singleEvents=False, showDeleted=False, maxResults=50,
            q=HOURS_TITLE, fields="items(status,summary,start,extendedProperties)"))
        return any(is_hours_event(e) for e in res.get("items", []))

    def upcoming(self, key: str, value: str, tmin: datetime) -> list[str]:
        """Ids of future, non-cancelled bookings of ours with private property key=value."""
        res = self._run(self.svc.events().list(
            calendarId=self.cid, timeMin=tmin.isoformat(), singleEvents=True, showDeleted=False, maxResults=250,
            privateExtendedProperty=f"{key}={value}", fields="items(id,status)"))
        return [e["id"] for e in res.get("items", []) if e.get("status") != "cancelled"]

    def upcoming_events(self, key: str, value: str, tmin: datetime) -> list[dict]:
        """Future, non-cancelled events of ours with private property key=value (id, start, properties only)."""
        res = self._run(self.svc.events().list(
            calendarId=self.cid, timeMin=tmin.isoformat(), singleEvents=True, showDeleted=False, maxResults=250,
            orderBy="startTime", privateExtendedProperty=f"{key}={value}",
            fields="items(id,status,start,extendedProperties)"))
        return [e for e in res.get("items", []) if e.get("status") != "cancelled"]

    def get(self, event_id: str) -> dict:
        return self._run(self.svc.events().get(calendarId=self.cid, eventId=event_id))

    def insert(self, body: dict) -> dict:
        return self._run(self.svc.events().insert(calendarId=self.cid, body=body))

    def update(self, event_id: str, body: dict) -> dict:
        return self._run(self.svc.events().patch(calendarId=self.cid, eventId=event_id, body=body))

    def delete(self, event_id: str) -> None:
        self._run(self.svc.events().delete(calendarId=self.cid, eventId=event_id))


# --------------------------------------------------------------------------- booking logic

def _err(message: str, status: str = "error") -> dict:
    return {"status": status, "booked": False, "message": message}


class Booker:
    def __init__(self, cfg: Config, cal, secret: bytes, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 visitor: str = ""):
        self.cfg, self.cal, self.secret, self.clock = cfg, cal, secret, clock
        self.visitor = visitor.strip()[:200]
        self.vhash = visitor_hash(secret, cfg.calendar_id, self.visitor) if self.visitor else ""

    # -- helpers
    def _start(self, day: str, at: str) -> datetime:
        try:
            d, t = date.fromisoformat(day.strip()), time.fromisoformat(at.strip())
        except ValueError:
            raise ValueError("Use date as YYYY-MM-DD and time as HH:MM (24h, business timezone).")
        s = _local(self.cfg, d, t.replace(second=0, microsecond=0))
        if s is None:
            raise ValueError("That local time does not exist (daylight saving change).")
        return s

    def _alternatives(self, near: date, n: int = 5) -> list[dict]:
        out, now = [], self.clock()
        d0 = max(near, now.astimezone(self.cfg.tz).date())
        lo, hi = day_window(self.cfg, d0, 14)
        try:
            sch = self.cal.schedule(lo, hi)
        except CalendarUnavailable:
            return []
        for i in range(14):
            d = d0 + timedelta(days=i)
            f = free_slots(self.cfg, d, sch.windows, sch.busy, now)
            if f:
                out.append(fmt_slot_day(self.cfg, d, f[:3]))
            if len(out) >= n:
                break
        return out

    def _is_mine(self, ev: dict) -> bool:
        """Made through this server AND by this visitor."""
        p = ev.get("extendedProperties", {}).get("private", {})
        return p.get(MARKER) == "1" and bool(self.vhash) and hmac.compare_digest(p.get(VISITOR_KEY, ""), self.vhash)

    def _view(self, ev: dict, status: str) -> dict:
        s = _parse_dt(ev["start"]["dateTime"], self.cfg.tz).astimezone(self.cfg.tz)
        return {"status": status, "booked": status == "booked", "booking_id": ev["id"],
                "date": s.date().isoformat(), "time": s.strftime("%H:%M"), "weekday": s.strftime("%A"),
                "duration_minutes": self.cfg.slot_minutes, "timezone": self.cfg.tz_name}

    def _lost_race(self, ev_id: str, start: datetime, created: datetime) -> bool:
        """After writing, if another event overlaps our slot and sorts before us, we lose."""
        end = start + timedelta(minutes=self.cfg.slot_minutes)
        gap = timedelta(minutes=self.cfg.buffer_minutes)
        for b in self.cal.busy(start - gap, end + gap, ignore_id=ev_id):
            if b.start < end + gap and b.end > start - gap and (b.created, b.id) < (created, ev_id):
                return True
        return False

    # -- tools
    def slots(self, date_from: str = "", date_to: str = "") -> dict:
        now = self.clock()
        today = now.astimezone(self.cfg.tz).date()
        try:
            d0 = date.fromisoformat(date_from) if date_from else today
            d1 = date.fromisoformat(date_to) if date_to else d0 + timedelta(days=6)
        except ValueError:
            return _err("Use dates as YYYY-MM-DD.", "invalid")
        d0 = max(d0, today)
        if d1 < d0:
            return _err("date_to is before date_from.", "invalid")
        d1 = min(d1, d0 + timedelta(days=MAX_RANGE_DAYS - 1))
        lo, hi = day_window(self.cfg, d0, (d1 - d0).days + 1)
        try:
            sch = self.cal.schedule(lo, hi)
            if not sch.windows and not self.cal.has_hours(now):
                return {"status": "no_hours", "booked": False,
                        "message": "Online booking is not available right now (no bookable hours are set). Tell the visitor politely "
                                   "and offer to take their contact details for the team. Do not retry."}
        except CalendarUnavailable as e:
            return _err(f"Could not read availability: {e} Tell the visitor you cannot check times right now.")
        days = []
        for i in range((d1 - d0).days + 1):
            d = d0 + timedelta(days=i)
            f = free_slots(self.cfg, d, sch.windows, sch.busy, now)
            if f:
                days.append(fmt_slot_day(self.cfg, d, f))
        return {"status": "ok", "timezone": self.cfg.tz_name, "slot_minutes": self.cfg.slot_minutes,
                "from": d0.isoformat(), "to": d1.isoformat(), "days": days,
                "note": "Times are in the business timezone. Only free times are listed."}

    def _no_visitor(self) -> Optional[dict]:
        if self.vhash:
            return None
        return _err("NOT done: this chat has no visitor identity, so bookings are disabled. Tell the visitor to contact the team directly.")

    def book(self, day: str, at: str, name: str, contact: str, notes: str = "") -> dict:
        if (bad := self._no_visitor()):
            return bad
        name, contact, notes = sanitize_text(name, 100), sanitize_text(contact, 100), sanitize_text(notes, 300)
        if not name:
            return _err("Ask the visitor for their name before booking.", "invalid")
        if not is_valid_contact(contact):
            return _err("Ask the visitor for a valid email address or phone number before booking.", "invalid")
        try:
            start = self._start(day, at)
        except ValueError as e:
            return _err(str(e), "invalid")
        end = start + timedelta(minutes=self.cfg.slot_minutes)
        eid = make_event_id(self.secret, self.cfg.calendar_id, start, name, contact, self.vhash)

        existing = None
        try:
            existing = self.cal.get(eid)
        except NotFound:
            pass
        except CalendarUnavailable as e:
            return _err(f"NOT booked: could not reach the calendar. {e} Tell the visitor it did not go through and try again.")
        if existing and existing.get("status") != "cancelled" and self._is_mine(existing):
            return self._view(existing, "booked")  # retry of an already-made booking

        try:
            # Caps. Neither answer says anything about other people, their contacts or their bookings.
            if len(self.cal.upcoming(MARKER, "1", self.clock())) >= self.cfg.max_upcoming:
                return {"status": "limit_reached", "booked": False,
                        "message": "Online booking is full right now. Do not retry. Offer to take the visitor's contact details for the team."}
            if len(self.cal.upcoming(VISITOR_KEY, self.vhash, self.clock())) >= self.cfg.max_per_visitor:
                return {"status": "limit_reached", "booked": False,
                        "message": f"This visitor already has {self.cfg.max_per_visitor} upcoming bookings (the maximum). "
                                   "To change one, use reschedule_booking or cancel_booking with its booking reference. Do not book again."}
            d = start.astimezone(self.cfg.tz).date()
            lo, hi = day_window(self.cfg, d)
            sch = self.cal.schedule(lo, hi)
            grid = start in grid_slots(self.cfg, d, sch.windows)
            if not (grid and is_free(self.cfg, start, sch.busy, self.clock())):
                return {"status": "slot_taken" if grid else "invalid_slot", "booked": False,
                        "message": ("That time is no longer free." if grid else
                                    "That time is not an offered slot (outside the bookable hours, too soon or too far ahead)."),
                        "alternatives": self._alternatives(d)}
            body = {
                "id": eid,
                "summary": f"{self.cfg.title}: {name}",
                "description": "Booked via Unibot website chat.\n"
                               f"Name: {name}\nContact: {contact}" + (f"\nVisitor notes: {notes}" if notes else ""),
                "start": {"dateTime": start.isoformat(), "timeZone": self.cfg.tz_name},
                "end": {"dateTime": end.isoformat(), "timeZone": self.cfg.tz_name},
                "extendedProperties": {"private": {MARKER: "1", VISITOR_KEY: self.vhash}},
                "reminders": {"useDefault": True},
            }
            try:
                ev = self.cal.insert(body)
            except AlreadyExists:  # same id: ours from a cancelled/retried call
                old = self.cal.get(eid)
                if old.get("status") != "cancelled" and self._is_mine(old):
                    return self._view(old, "booked")
                body.pop("id")
                body["status"] = "confirmed"
                ev = self.cal.update(eid, body)
            if self._lost_race(eid, start, _parse_dt(ev.get("created", self.clock().isoformat()), self.cfg.tz)):
                self.cal.delete(eid)
                return {"status": "slot_taken", "booked": False, "message": "Someone else just took that time.",
                        "alternatives": self._alternatives(start.astimezone(self.cfg.tz).date())}
            return self._view(ev, "booked")
        except CalendarUnavailable as e:
            return _err(f"NOT confirmed: {e} Do not tell the visitor it is booked. Retrying with the same details is safe.")

    def mine(self) -> dict:
        """Read-only: this visitor's upcoming bookings. Lets the agent check the real state, e.g. after a timeout."""
        if (bad := self._no_visitor()):
            return bad
        try:
            evs = [e for e in self.cal.upcoming_events(VISITOR_KEY, self.vhash, self.clock()) if self._is_mine(e)]
        except CalendarUnavailable as e:
            return _err(f"Could not read the calendar: {e}")
        return {"status": "ok", "bookings": [self._view(e, "booked") for e in evs]}

    def _own(self, booking_id: str) -> dict:
        if not self.vhash:
            raise NotFound()
        ev = self.cal.get(sanitize_text(booking_id, 64))  # raises NotFound
        if not self._is_mine(ev) or ev.get("status") == "cancelled":
            raise NotFound()
        return ev

    def reschedule(self, booking_id: str, day: str, at: str) -> dict:
        if (bad := self._no_visitor()):
            return bad
        try:
            start = self._start(day, at)
            ev = self._own(booking_id)
            end = start + timedelta(minutes=self.cfg.slot_minutes)
            old = _parse_dt(ev["start"]["dateTime"], self.cfg.tz)
            if old == start:
                return self._view(ev, "booked")
            d = start.astimezone(self.cfg.tz).date()
            lo, hi = day_window(self.cfg, d)
            sch = self.cal.schedule(lo, hi, ignore_id=ev["id"])
            grid = start in grid_slots(self.cfg, d, sch.windows)
            if not (grid and is_free(self.cfg, start, sch.busy, self.clock())):
                return {"status": "slot_taken" if grid else "invalid_slot", "booked": False,
                        "message": "That time is not available. The old booking is unchanged.",
                        "alternatives": self._alternatives(d)}
            new = self.cal.update(ev["id"], {"start": {"dateTime": start.isoformat(), "timeZone": self.cfg.tz_name},
                                             "end": {"dateTime": end.isoformat(), "timeZone": self.cfg.tz_name}})
            if self._lost_race(ev["id"], start, _parse_dt(ev.get("created", ""), self.cfg.tz)):
                self.cal.update(ev["id"], {"start": ev["start"], "end": ev["end"]})
                return {"status": "slot_taken", "booked": False, "message": "Someone else just took that time. The old booking is unchanged.",
                        "alternatives": self._alternatives(d)}
            return self._view(new, "booked")
        except ValueError as e:
            return _err(str(e), "invalid")
        except NotFound:
            return _err("No such booking in this conversation. Nothing was changed.", "not_found")
        except CalendarUnavailable as e:
            return _err(f"NOT changed: {e} The old booking is unchanged unless confirmed otherwise.")

    def cancel(self, booking_id: str) -> dict:
        if (bad := self._no_visitor()):
            return bad
        try:
            ev = self._own(booking_id)
            self.cal.delete(ev["id"])
            return {"status": "cancelled", "cancelled": True, "booking_id": ev["id"]}
        except NotFound:
            return _err("No such booking (it may already be cancelled). Nothing was changed.", "not_found")
        except CalendarUnavailable as e:
            return _err(f"NOT cancelled: {e}")


# --------------------------------------------------------------------------- setup check

def _default_hours_event(cfg: Config, now: datetime) -> dict:
    d = now.astimezone(cfg.tz).date() + timedelta(days=1)
    while d.weekday() > 4:
        d += timedelta(days=1)
    return {"summary": HOURS_TITLE,
            "description": "Visitors can book online only inside this event. Edit, move or delete single days freely; "
                           "add more events with this exact title for other hours. Changes apply to the next chat message.",
            "start": {"dateTime": f"{d.isoformat()}T10:00:00", "timeZone": cfg.tz_name},
            "end": {"dateTime": f"{d.isoformat()}T18:00:00", "timeZone": cfg.tz_name},
            "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"],
            "transparency": "transparent", "reminders": {"useDefault": False}}


def check_setup(service, cfg: Config, sa_email: str, create_hours: bool = False,
                clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> dict:
    """Tell us exactly what is wrong with a client's calendar setup. Used by ops, not the visitor agent.
    create_hours=True adds the default "Bookable hours" event (Mon-Fri 10:00-18:00) once, only if the calendar has none."""
    from googleapiclient.errors import HttpError
    checks: list[dict] = []

    def add(name: str, ok: bool, fix: str = ""):
        checks.append({"check": name, "ok": ok, **({"fix": fix} if fix else {})})
        return ok

    add("config", True)
    cal = None
    try:
        cal = service.calendarList().get(calendarId=cfg.calendar_id).execute(num_retries=2)
    except HttpError as e:
        if e.resp.status == 404:
            try:  # shared calendars are not in the account's list until subscribed
                cal = service.calendarList().insert(body={"id": cfg.calendar_id}).execute(num_retries=2)
            except HttpError as e2:
                add("calendar reachable", False,
                    f"Calendar not found or not shared. Check the calendar ID is exact and share the calendar with "
                    f"{sa_email} with permission 'Make changes to events' (Google Calendar > Settings and sharing > Share with specific people). ({e2.resp.status})")
        else:
            add("calendar reachable", False, f"Google answered {e.resp.status}. Retry; if it persists check the service account is enabled.")
    except Exception as e:  # network
        add("calendar reachable", False, f"Could not reach Google: {type(e).__name__}.")
    if cal:
        add("calendar reachable", True)
        role = cal.get("accessRole", "")
        if role in ("owner", "writer"):
            add("write access", True)
        else:
            add("write access", False, f"The service account has '{role}' access (read-only). Change the share to 'Make changes to events' for {sa_email}.")
        add("timezone", True, f"Calendar timezone is {cal.get('timeZone', '?')}; bookings use {cfg.tz_name}.")
        gc = GoogleCalendar(service, cfg.calendar_id, cfg.tz)
        try:
            has = gc.has_hours(clock())
            if not has and create_hours and role in ("owner", "writer"):
                gc.insert(_default_hours_event(cfg, clock()))
                has = True
                add("bookable hours", True, f"Created '{HOURS_TITLE}': Monday to Friday 10:00-18:00 {cfg.tz_name}. Edit it in Google Calendar.")
            elif has:
                add("bookable hours", True)
            else:
                add("bookable hours", False,
                    f"No '{HOURS_TITLE}' event in the calendar, so no times are offered. Create a (recurring) event with exactly "
                    f"that title for the hours visitors may book, e.g. Monday to Friday 10:00-18:00.")
        except CalendarUnavailable as e:
            add("bookable hours", False, f"Could not read the calendar: {e}")
    ok = all(c["ok"] for c in checks)
    return {"ok": ok, "service_account": sa_email, "calendar_id": cfg.calendar_id, "checks": checks}
