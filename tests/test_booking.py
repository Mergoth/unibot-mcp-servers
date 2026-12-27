"""Unit tests for the visitor booking logic (slots, daylight saving, conflicts, idempotency, privacy)."""
import os
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../mcp-servers/google-calendar")))
import booking as b  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 3, 20, 8, 0, tzinfo=UTC)  # Friday, before the 29 Mar daylight saving change


def cfg(**kw):
    return b.parse_config({"X-Calendar-Id": "cal@x", **kw})


class FakeCalendar:
    """In-memory stand-in for GoogleCalendar. Events are stored like Google returns them."""

    def __init__(self, hours=True):
        self.events: dict[str, dict] = {}
        self.n = 0
        self.fail = None
        self.before_insert = None  # hook to simulate another visitor winning a race
        if hours:  # like a client calendar with a recurring Mon-Fri 10:00-18:00 "Bookable hours" event
            self.add_hours(date(2026, 3, 1), date(2026, 12, 31), "10:00", "18:00")

    def add_hours(self, d0, d1, t0, t1, days=range(5), tag="h", tz="Europe/Madrid"):
        """One expanded 'Bookable hours' instance per matching local day (what Google gives with singleEvents)."""
        d = d0
        while d <= d1:
            if d.weekday() in days:
                s0 = datetime.combine(d, datetime.strptime(t0, "%H:%M").time(), tzinfo=ZoneInfo(tz))
                s1 = datetime.combine(d, datetime.strptime(t1, "%H:%M").time(), tzinfo=ZoneInfo(tz))
                eid = f"{tag}-{d.isoformat()}-{t0}"
                self.events[eid] = {"id": eid, "status": "confirmed", "summary": "Bookable hours", "created": NOW.isoformat(),
                                    "start": {"dateTime": s0.isoformat()}, "end": {"dateTime": s1.isoformat()}}
            d += timedelta(days=1)

    @property
    def bookings(self):
        return {k: v for k, v in self.events.items() if v.get("summary") != "Bookable hours"}

    def clear_hours(self):
        self.events = {k: v for k, v in self.events.items() if not b.is_hours_event(v)}

    def delete_hours_day(self, day):
        for e in self.events.values():
            if b.is_hours_event(e) and e["start"]["dateTime"].startswith(day):
                e["status"] = "cancelled"

    def has_hours(self, tmin):
        self._guard()
        return any(b.is_hours_event(e) for e in self.events.values())

    def schedule(self, tmin, tmax, ignore_id=""):
        self._guard()
        evs = [e for e in self.events.values() if e["status"] != "cancelled"
               and datetime.fromisoformat(e["start"]["dateTime"]) < tmax and datetime.fromisoformat(e["end"]["dateTime"]) > tmin]
        return b.schedule_from_events(evs, ZoneInfo("Europe/Madrid"), ignore_id)

    def _guard(self):
        if self.fail:
            raise self.fail

    def add_foreign(self, eid, start, end, created=None, **extra):
        self.n += 1
        self.events[eid] = {"id": eid, "status": "confirmed", "start": {"dateTime": start.isoformat()},
                            "end": {"dateTime": end.isoformat()}, "summary": "PRIVATE owner meeting",
                            "created": (created or NOW - timedelta(days=1)).isoformat(), **extra}

    def busy(self, tmin, tmax, ignore_id=""):
        return self.schedule(tmin, tmax, ignore_id).busy

    def upcoming(self, key, value, tmin):
        self._guard()
        return [e["id"] for e in self.events.values() if e["status"] != "cancelled"
                and e.get("extendedProperties", {}).get("private", {}).get(key) == value]

    def upcoming_events(self, key, value, tmin):
        self._guard()
        return [e for e in self.events.values() if e["status"] != "cancelled"
                and e.get("extendedProperties", {}).get("private", {}).get(key) == value]

    def get(self, eid):
        self._guard()
        if eid not in self.events:
            raise b.NotFound()
        return self.events[eid]

    def insert(self, body):
        self._guard()
        if self.before_insert:
            hook, self.before_insert = self.before_insert, None
            hook(self)
        if body["id"] in self.events:
            raise b.AlreadyExists()
        self.n += 1
        ev = {**body, "status": "confirmed", "created": (NOW + timedelta(seconds=self.n)).isoformat()}
        ev["start"] = {"dateTime": body["start"]["dateTime"]}
        ev["end"] = {"dateTime": body["end"]["dateTime"]}
        self.events[body["id"]] = ev
        return ev

    def update(self, eid, body):
        self._guard()
        self.events[eid].update(body)
        self.events[eid]["status"] = body.get("status", self.events[eid]["status"])
        return self.events[eid]

    def delete(self, eid):
        self._guard()
        if eid not in self.events:
            raise b.NotFound()
        self.events[eid]["status"] = "cancelled"


@pytest.fixture
def cal():
    return FakeCalendar()


def booker(cal, visitor="visitor-1", **kw):
    return b.Booker(cfg(**kw), cal, b"secret", clock=lambda: NOW, visitor=visitor)


def local(day, hhmm, tz_name="Europe/Madrid"):
    from zoneinfo import ZoneInfo
    h, m = map(int, hhmm.split(":"))
    y, mo, d = map(int, day.split("-"))
    return datetime(y, mo, d, h, m, tzinfo=ZoneInfo(tz_name))


# ---- config ----

def test_defaults():
    c = cfg()
    assert (c.tz_name, c.slot_minutes, c.buffer_minutes, c.notice_hours) == ("Europe/Madrid", 30, 15, 12)
    assert not hasattr(c, "hours")  # hours live in the calendar, not in config


@pytest.mark.parametrize("hdrs", [{"X-Timezone": "Mars/Base"}, {"X-Slot-Minutes": "abc"}])
def test_bad_config_is_explained(hdrs):
    with pytest.raises(b.ConfigError):
        cfg(**hdrs)


def test_missing_calendar_id():
    with pytest.raises(b.ConfigError, match="X-Calendar-Id"):
        b.parse_config({})


def test_working_hours_header_is_ignored():
    assert cfg(**{"X-Working-Hours": "sat 10:00-12:00"}).calendar_id == "cal@x"


# ---- slots ----

def test_slots_respect_hours_weekends_and_notice(cal):
    r = booker(cal).slots("2026-03-20", "2026-03-24")
    days = {d["date"]: d["times"] for d in r["days"]}
    assert "2026-03-20" not in days  # Friday: <12h notice (earliest 20:00 UTC = 21:00 local, after hours)
    assert "2026-03-21" not in days and "2026-03-22" not in days  # weekend
    assert days["2026-03-23"][0] == "10:00" and days["2026-03-23"][-1] == "17:30" and len(days["2026-03-23"]) == 16


def test_notice_boundary(cal):
    # NOW is 09:00 Madrid. 12h notice -> first possible start 21:00 local; custom hours open late.
    cal.clear_hours()
    cal.add_hours(date(2026, 3, 20), date(2026, 3, 20), "20:00", "23:00")
    r = booker(cal).slots("2026-03-20", "2026-03-20")
    assert r["days"][0]["times"] == ["21:00", "21:30", "22:00", "22:30"]


def test_buffer_blocks_neighbours_and_hides_details(cal):
    cal.add_foreign("o1", local("2026-03-23", "11:00"), local("2026-03-23", "11:30"))
    r = booker(cal).slots("2026-03-23", "2026-03-23")
    times = r["days"][0]["times"]
    assert "10:00" in times and "12:00" in times
    assert not {"10:30", "11:00", "11:30"} & set(times)  # 15 min buffer each side
    assert "PRIVATE" not in str(r) and set(r) <= {"status", "timezone", "slot_minutes", "from", "to", "days", "note"}


def test_all_day_and_transparent_events(cal):
    cal.events["x"] = {"id": "x", "status": "confirmed", "start": {"dateTime": local("2026-03-23", "00:00").isoformat()},
                       "end": {"dateTime": local("2026-03-24", "00:00").isoformat()}, "created": NOW.isoformat()}
    r = booker(cal).slots("2026-03-23", "2026-03-24")
    assert [d["date"] for d in r["days"]] == ["2026-03-24"]
    cal.events["x"]["transparency"] = "transparent"
    assert len(booker(cal).slots("2026-03-23", "2026-03-23")["days"]) == 1


def test_range_capped_and_past_clamped(cal):
    r = booker(cal).slots("2026-01-01", "2026-12-31")
    assert r["from"] == "2026-03-20" and r["to"] == "2026-04-02"  # 14 days


def test_max_days_ahead(cal):
    r = booker(cal, **{"X-Max-Days-Ahead": "5"}).slots("2026-03-20", "2026-04-02")
    assert [d["date"] for d in r["days"]] == ["2026-03-23", "2026-03-24"]  # 25th 10:00 local is beyond now+5d


# ---- daylight saving ----

def _grid(cal, c, day):
    d = date.fromisoformat(day)
    lo, hi = b.day_window(c, d)
    return b.grid_slots(c, d, cal.schedule(lo, hi).windows)


def test_dst_offsets_follow_the_calendar_not_a_fixed_offset():
    cal = FakeCalendar(hours=False)
    cal.add_hours(date(2026, 3, 28), date(2026, 3, 30), "10:00", "11:00", days=range(7))
    winter = _grid(cal, cfg(), "2026-03-28")[0]
    summer = _grid(cal, cfg(), "2026-03-30")[0]
    assert winter.utcoffset() == timedelta(hours=1) and summer.utcoffset() == timedelta(hours=2)
    assert winter.astimezone(UTC).hour == 9 and summer.astimezone(UTC).hour == 8  # same local 10:00


def test_dst_gap_skips_nonexistent_times_and_keeps_real_length():
    cal = FakeCalendar(hours=False)  # 2026-03-29: 02:00-03:00 does not exist
    cal.add_hours(date(2026, 3, 29), date(2026, 3, 29), "01:00", "04:00", days=range(7))
    starts = [s.strftime("%H:%M") for s in _grid(cal, cfg(), "2026-03-29")]
    assert starts == ["01:00", "01:30", "03:00", "03:30"]
    with pytest.raises(ValueError, match="daylight"):
        b.Booker(cfg(), FakeCalendar(), b"s")._start("2026-03-29", "02:30")


def test_dst_fall_back_day_has_one_slot_per_wall_clock_time():
    cal = FakeCalendar(hours=False)  # 2026-10-25, 02:00-03:00 happens twice
    cal.add_hours(date(2026, 10, 25), date(2026, 10, 25), "02:00", "04:00", days=range(7))
    starts = _grid(cal, cfg(), "2026-10-25")
    assert [s.strftime("%H:%M") for s in starts] == ["02:00", "02:30", "03:00", "03:30"]


def test_clock_change_week_keeps_local_hours():
    """Monday after the 29 Mar change: owner's 10:00-18:00 is still 10:00-18:00 local (Google expands in the event timezone)."""
    cal = FakeCalendar()
    r = booker(cal).slots("2026-03-27", "2026-03-31")
    days = {d["date"]: d["times"] for d in r["days"]}
    assert days["2026-03-27"][0] == "10:00" and days["2026-03-30"][0] == "10:00" and days["2026-03-30"][-1] == "17:30"


def test_other_timezone():
    cal = FakeCalendar(hours=False)
    cal.add_hours(date(2026, 3, 23), date(2026, 3, 23), "09:00", "10:00", days=range(7), tz="America/New_York")
    c = cfg(**{"X-Timezone": "America/New_York"})
    s = _grid(cal, c, "2026-03-23")[0]
    assert s.astimezone(UTC).hour == 13  # EDT, UTC-4 already (US changed on 8 Mar)


# ---- booking ----

def test_book_creates_plain_event_without_attendees(cal):
    r = booker(cal).book("2026-03-23", "10:00", "  <b>Ana</b> <script>alert(1)</script>", "ana@example.com", "<img src=x onerror=1>hi & bye")
    assert r["status"] == "booked" and r["booked"] and r["time"] == "10:00" and r["timezone"] == "Europe/Madrid"
    ev = cal.events[r["booking_id"]]
    assert "attendees" not in ev and ev["extendedProperties"]["private"][b.MARKER] == "1"
    assert "ana@example.com" not in str(ev["extendedProperties"]) and "visitor-1" not in str(ev["extendedProperties"])  # only hashes as metadata
    assert ev["summary"] == "Consultation: Ana"
    assert "<" not in ev["description"] and ">" not in ev["description"] and "alert" not in ev["description"]
    assert "ana@example.com" in ev["description"]
    assert ev["start"]["dateTime"].startswith("2026-03-23T10:00:00+01:00")


def test_book_validates_input(cal):
    bk = booker(cal)
    assert bk.book("2026-03-23", "10:00", "", "ana@example.com")["status"] == "invalid"
    assert bk.book("2026-03-23", "10:00", "Ana", "not a contact")["status"] == "invalid"
    assert bk.book("tomorrow", "10:00", "Ana", "ana@example.com")["status"] == "invalid"
    assert not cal.bookings


@pytest.mark.parametrize("day,at", [("2026-03-23", "10:10"), ("2026-03-23", "09:30"), ("2026-03-23", "18:00"),
                                    ("2026-03-21", "10:00"), ("2026-03-20", "10:00"), ("2026-03-18", "10:00")])
def test_book_rejects_non_offered_slots(cal, day, at):
    r = booker(cal).book(day, at, "Ana", "ana@example.com")
    assert not r["booked"] and r["status"] in ("invalid_slot", "slot_taken") and not cal.bookings


def test_retry_is_idempotent(cal):
    bk = booker(cal)
    a = bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")
    c = bk.book("2026-03-23", "10:00", "Ana", "ANA@example.com")
    assert a["booking_id"] == c["booking_id"] and a["status"] == c["status"] == "booked"
    assert len(cal.bookings) == 1


def test_per_visitor_cap_then_free_again_after_cancel(cal):
    bk = booker(cal, **{"X-Max-Bookings-Per-Visitor": "2"})
    ids = [bk.book(f"2026-03-2{d}", "10:00", "Ana", "ana@example.com")["booking_id"] for d in (3, 4)]
    third = bk.book("2026-03-25", "10:00", "Ana", "ana@example.com")
    assert third["status"] == "limit_reached" and not third["booked"]
    assert not any(i in str(third) for i in ids)
    assert len([e for e in cal.bookings.values() if e["status"] != "cancelled"]) == 2
    assert bk.cancel(ids[0])["cancelled"]
    assert bk.book("2026-03-25", "10:00", "Ana", "ana@example.com")["status"] == "booked"


def test_total_cap_stops_a_bot_with_many_identities(cal):
    for i in range(3):
        assert booker(cal, f"bot-{i}", **{"X-Max-Upcoming-Bookings": "3"}).book(f"2026-03-{23 + i}", "10:00", f"Bot{i}", f"bot{i}@example.com")["booked"]
    r = booker(cal, "bot-9", **{"X-Max-Upcoming-Bookings": "3"}).book("2026-03-26", "10:00", "Bot9", "bot9@example.com")
    assert r["status"] == "limit_reached" and not r["booked"] and len(cal.bookings) == 3
    # a real visitor gets a polite, generic answer that mentions no one else
    assert "bot" not in r["message"].lower() and "@" not in str(r)


def test_cap_headers_validated():
    assert cfg().max_per_visitor == 2 and cfg().max_upcoming == 30
    with pytest.raises(b.ConfigError):
        cfg(**{"X-Max-Bookings-Per-Visitor": "0"})
    with pytest.raises(b.ConfigError):
        cfg(**{"X-Max-Upcoming-Bookings": "many"})


def test_typing_someone_elses_contact_reveals_and_changes_nothing(cal):
    """Visitor B knows Ana's name, email and slot (or even her reference): no leak, no change."""
    ana, eve = booker(cal, "ana-chat"), booker(cal, "eve-chat")
    first = ana.book("2026-03-23", "10:00", "Ana", "ana@example.com")
    ref = first["booking_id"]
    # same details, same slot: slot_taken like for any stranger, no reference, no hint a booking exists for that contact
    r = eve.book("2026-03-23", "10:00", "Ana", "ana@example.com")
    assert r["status"] == "slot_taken" and ref not in str(r) and "already" not in str(r).lower()
    # same contact, another slot: simply a new booking of Eve's own, different id
    r2 = eve.book("2026-03-24", "10:00", "Ana", "ana@example.com")
    assert r2["status"] == "booked" and r2["booking_id"] != ref
    # even holding the reference, Eve cannot cancel or move it; answer equals "no such booking"
    nothing = eve.cancel("doesnotexist")
    assert eve.cancel(ref) == nothing and eve.reschedule(ref, "2026-03-25", "10:00")["status"] == "not_found"
    assert cal.events[ref]["status"] == "confirmed" and cal.events[ref]["start"]["dateTime"].startswith("2026-03-23T10:00")
    # Ana still can
    assert ana.reschedule(ref, "2026-03-25", "10:00")["status"] == "booked"


def test_no_visitor_identity_blocks_every_write(cal):
    bk = booker(cal, visitor="")
    assert bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")["status"] == "error"
    assert bk.cancel("x" * 16)["booked"] is False
    assert bk.reschedule("x" * 16, "2026-03-24", "10:00")["status"] == "error"
    assert not cal.bookings and bk.slots()["status"] == "ok"  # reading free times needs no identity


def test_second_visitor_same_slot_is_offered_alternatives(cal):
    bk = booker(cal)
    bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")
    r = bk.book("2026-03-23", "10:00", "Luis", "luis@example.com")
    assert r["status"] == "slot_taken" and not r["booked"] and len(cal.bookings) == 1
    assert r["alternatives"] and "10:00" not in r["alternatives"][0]["times"]


def test_adjacent_slot_blocked_by_buffer(cal):
    bk = booker(cal)
    bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")
    assert bk.book("2026-03-23", "10:30", "Luis", "luis@example.com")["status"] == "slot_taken"
    assert bk.book("2026-03-23", "11:00", "Marta", "marta@example.com")["status"] == "booked"


def test_race_only_one_visitor_wins(cal):
    """Visitor B's request passes the free check, then A inserts first: B must notice and back out."""
    bk = booker(cal)
    rival = booker(cal)

    def a_wins(c):
        rival.book("2026-03-23", "14:00", "Ana", "ana@example.com")
    cal.before_insert = a_wins
    r = bk.book("2026-03-23", "14:00", "Luis", "luis@example.com")
    live = [e for e in cal.bookings.values() if e["status"] != "cancelled"]
    assert len(live) == 1 and "Ana" in live[0]["summary"]
    assert r["status"] == "slot_taken" and not r["booked"]


def test_race_loser_is_the_later_event_not_both(cal):
    """Both inserted before either verified: exactly one survives."""
    bk = booker(cal)
    cal.before_insert = lambda c: c.add_foreign("early", local("2026-03-23", "14:00"), local("2026-03-23", "14:30"), created=NOW - timedelta(seconds=5), extendedProperties={"private": {b.MARKER: "1"}})
    r = bk.book("2026-03-23", "14:00", "Luis", "luis@example.com")
    assert r["status"] == "slot_taken"
    assert cal.events["early"]["status"] == "confirmed"


def test_rebook_after_cancel_reuses_event_id(cal):
    bk = booker(cal)
    first = bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")
    assert bk.cancel(first["booking_id"])["cancelled"]
    again = bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")
    assert again["status"] == "booked" and cal.events[again["booking_id"]]["status"] == "confirmed"


# ---- reschedule / cancel / ownership ----

def test_reschedule_and_cancel_own_booking(cal):
    bk = booker(cal)
    bid = bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")["booking_id"]
    r = bk.reschedule(bid, "2026-03-24", "15:00")
    assert r["status"] == "booked" and r["date"] == "2026-03-24" and r["time"] == "15:00" and r["booking_id"] == bid
    assert len([e for e in cal.bookings.values() if e["status"] != "cancelled"]) == 1
    assert bk.cancel(bid)["status"] == "cancelled"
    assert bk.cancel(bid)["status"] == "not_found"  # second cancel does not pretend anything changed


def test_reschedule_to_taken_slot_keeps_old_booking(cal):
    bk = booker(cal)
    bid = bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")["booking_id"]
    bk.book("2026-03-24", "10:00", "Luis", "luis@example.com")
    r = bk.reschedule(bid, "2026-03-24", "10:00")
    assert r["status"] == "slot_taken" and r["alternatives"]
    assert cal.events[bid]["start"]["dateTime"].startswith("2026-03-23T10:00")


def test_reschedule_into_own_neighbour_window_is_allowed(cal):
    bk = booker(cal)
    bid = bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")["booking_id"]
    assert bk.reschedule(bid, "2026-03-23", "10:30")["status"] == "booked"  # own event does not block itself


def test_cannot_touch_owner_events_or_guess_ids(cal):
    cal.add_foreign("owner-meeting", local("2026-03-23", "10:00"), local("2026-03-23", "11:00"))
    bk = booker(cal)
    assert bk.cancel("owner-meeting")["status"] == "not_found"
    assert bk.reschedule("owner-meeting", "2026-03-24", "10:00")["status"] == "not_found"
    assert bk.cancel("doesnotexist")["status"] == "not_found"
    assert cal.events["owner-meeting"]["status"] == "confirmed"


def test_booking_ids_are_unguessable_and_per_visitor(cal):
    mk = lambda secret=b"k1", contact="a@x.com", visitor="v1": b.make_event_id(secret, "c", local("2026-03-23", "10:00"), "ana", contact, visitor)
    a = mk()
    assert a == mk() and a != mk(secret=b"k2") and a != mk(contact="other@x.com") and a != mk(visitor="v2")
    assert len(a) == 16 and set(a) <= set("0123456789abcdefghijklmnopqrstuv")


# ---- honest failures ----

def test_google_down_never_claims_booked(cal):
    cal.fail = b.CalendarUnavailable("Google Calendar did not answer (timeout).")
    bk = booker(cal)
    for r in (bk.book("2026-03-23", "10:00", "Ana", "ana@example.com"), bk.slots(), bk.cancel("x"),
              bk.reschedule("x", "2026-03-23", "10:00")):
        assert r.get("booked") is not True and r.get("status") != "booked"
    assert "NOT" in bk.book("2026-03-23", "10:00", "Ana", "ana@example.com")["message"]


def test_insert_failure_after_check_is_reported_not_booked(cal):
    orig = cal.insert

    def boom(body):
        raise b.CalendarUnavailable("Google Calendar error 503.")
    cal.insert = boom
    r = booker(cal).book("2026-03-23", "10:00", "Ana", "ana@example.com")
    assert r["status"] == "error" and not r["booked"] and "NOT confirmed" in r["message"]
    cal.insert = orig
    assert booker(cal).book("2026-03-23", "10:00", "Ana", "ana@example.com")["booked"]  # retry works


# ---- setup check ----

class _Resp:
    def __init__(self, status):
        self.status, self.reason = status, "x"


def _http_error(status):
    from googleapiclient.errors import HttpError
    return HttpError(_Resp(status), b"{}")


class _Req:
    def __init__(self, val):
        self.val = val

    def execute(self, num_retries=0):
        if isinstance(self.val, Exception):
            raise self.val
        return self.val


HOURS_ITEM = {"summary": "Bookable hours", "start": {"dateTime": "2026-03-23T10:00:00+01:00"}, "status": "confirmed"}


class _FakeSvc:
    def __init__(self, get, insert=None, event_items=(HOURS_ITEM,)):
        self._get, self._insert, self.items, self.inserted = get, insert, list(event_items), []

    def calendarList(self):
        return _CalList(self)

    def events(self):
        return _Events(self)


class _CalList:
    def __init__(self, svc):
        self.svc = svc

    def get(self, calendarId):
        return _Req(self.svc._get)

    def insert(self, body):
        return _Req(self.svc._insert)


class _Events:
    def __init__(self, svc):
        self.svc = svc

    def list(self, **kw):
        return _Req({"items": self.svc.items})

    def insert(self, calendarId, body):
        self.svc.inserted.append(body)
        self.svc.items.append({**body, "status": "confirmed", "start": {"dateTime": body["start"]["dateTime"] + "+01:00"}})
        return _Req({"id": "new"})


def test_setup_check_messages():
    c = cfg()
    ok = b.check_setup(_FakeSvc({"accessRole": "writer", "timeZone": "Europe/Madrid"}), c, "sa@x.iam")
    assert ok["ok"]
    ro = b.check_setup(_FakeSvc({"accessRole": "reader"}), c, "sa@x.iam")
    assert not ro["ok"] and "read-only" in str(ro) and "Make changes to events" in str(ro)
    nf = b.check_setup(_FakeSvc(_http_error(404), _http_error(404)), c, "sa@x.iam")
    assert not nf["ok"] and "not found or not shared" in str(nf) and "sa@x.iam" in str(nf)
    # shared but not yet subscribed: auto-subscribe then judge access
    sub = b.check_setup(_FakeSvc(_http_error(404), {"accessRole": "owner"}), c, "sa@x.iam")
    assert sub["ok"]


def test_setup_check_reports_missing_hours_and_creates_them_only_when_asked():
    c = cfg()
    cal = {"accessRole": "owner", "timeZone": "Europe/Madrid"}
    svc = _FakeSvc(cal, event_items=[])
    r = b.check_setup(svc, c, "sa@x.iam")
    assert not r["ok"] and "Bookable hours" in str(r) and not svc.inserted  # report only
    r = b.check_setup(svc, c, "sa@x.iam", create_hours=True, clock=lambda: NOW)
    assert r["ok"] and len(svc.inserted) == 1
    ev = svc.inserted[0]
    assert ev["summary"] == "Bookable hours" and ev["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"]
    assert ev["start"] == {"dateTime": "2026-03-23T10:00:00", "timeZone": "Europe/Madrid"}  # next weekday after Fri 20 Mar... Mon 23
    assert ev["end"]["dateTime"] == "2026-03-23T18:00:00"
    # an existing hours event is left alone
    b.check_setup(svc, c, "sa@x.iam", create_hours=True, clock=lambda: NOW)
    assert len(svc.inserted) == 1


def test_setup_check_does_not_create_hours_without_write_access():
    svc = _FakeSvc({"accessRole": "reader"}, event_items=[])
    r = b.check_setup(svc, cfg(), "sa@x.iam", create_hours=True)
    assert not r["ok"] and not svc.inserted


# ---- bookable hours live in the calendar ----

def test_hours_changed_in_calendar_apply_to_next_message(cal):
    assert booker(cal).slots("2026-03-23", "2026-03-23")["days"][0]["times"][0] == "10:00"
    cal.clear_hours()  # owner edits the recurring event to Mon-Fri 14:00-16:00
    cal.add_hours(date(2026, 3, 1), date(2026, 12, 31), "14:00", "16:00")
    assert booker(cal).slots("2026-03-23", "2026-03-23")["days"][0]["times"] == ["14:00", "14:30", "15:00", "15:30"]
    assert not booker(cal).book("2026-03-23", "10:00", "Ana", "ana@example.com")["booked"]
    assert booker(cal).book("2026-03-23", "14:30", "Ana", "ana@example.com")["booked"]


def test_one_day_deleted_in_calendar_is_not_offered_and_not_bookable(cal):
    cal.delete_hours_day("2026-03-24")  # holiday: owner deletes just that day
    r = booker(cal).slots("2026-03-23", "2026-03-25")
    assert [d["date"] for d in r["days"]] == ["2026-03-23", "2026-03-25"]
    refused = booker(cal).book("2026-03-24", "10:00", "Ana", "ana@example.com")
    assert refused["status"] == "invalid_slot" and not cal.bookings
    assert all(a["date"] != "2026-03-24" for a in refused["alternatives"])


def test_two_windows_in_one_day(cal):
    cal.clear_hours()
    cal.add_hours(date(2026, 3, 23), date(2026, 3, 23), "09:00", "11:00", tag="am")
    cal.add_hours(date(2026, 3, 23), date(2026, 3, 23), "15:00", "17:00", tag="pm")
    times = booker(cal).slots("2026-03-23", "2026-03-23")["days"][0]["times"]
    assert times == ["09:00", "09:30", "10:00", "10:30", "15:00", "15:30", "16:00", "16:30"]
    assert booker(cal).book("2026-03-23", "12:00", "Ana", "ana@example.com")["status"] == "invalid_slot"
    assert booker(cal).book("2026-03-23", "16:30", "Ana", "ana@example.com")["booked"]


def test_slot_must_fit_inside_the_window(cal):
    cal.clear_hours()
    cal.add_hours(date(2026, 3, 23), date(2026, 3, 23), "10:00", "10:45")
    assert booker(cal).slots("2026-03-23", "2026-03-23")["days"][0]["times"] == ["10:00"]


def test_other_events_still_block_inside_hours(cal):
    cal.add_foreign("o1", local("2026-03-23", "11:00"), local("2026-03-23", "12:00"))
    times = booker(cal).slots("2026-03-23", "2026-03-23")["days"][0]["times"]
    assert "10:00" in times and "11:00" not in times and "12:00" not in times and "12:30" in times


def test_no_hours_event_means_no_times_and_a_clear_message():
    cal = FakeCalendar(hours=False)
    r = booker(cal).slots("2026-03-23", "2026-03-30")
    assert r["status"] == "no_hours" and "days" not in r and "contact details" in r["message"]
    assert not booker(cal).book("2026-03-23", "10:00", "Ana", "ana@example.com")["booked"] and not cal.bookings


def test_hours_exist_but_none_in_range_is_not_the_no_hours_state(cal):
    cal.clear_hours()
    cal.add_hours(date(2026, 6, 1), date(2026, 6, 5), "10:00", "12:00")
    r = booker(cal).slots("2026-03-23", "2026-03-30")
    assert r["status"] == "ok" and r["days"] == []


def test_hours_event_is_not_busy_and_not_touchable_by_visitors(cal):
    sch = cal.schedule(local("2026-03-23", "00:00"), local("2026-03-24", "00:00"))
    assert len(sch.windows) == 1 and not sch.busy
    hid = "h-2026-03-23-10:00"
    bk = booker(cal)
    assert bk.cancel(hid)["status"] == "not_found"
    assert bk.reschedule(hid, "2026-03-24", "10:00")["status"] == "not_found"
    assert cal.events[hid]["status"] == "confirmed" and "Bookable" not in str(bk.mine())
    assert "Bookable" not in str(bk.slots("2026-03-23", "2026-03-23"))


def test_a_booking_titled_like_the_hours_event_does_not_count_as_hours():
    ev = {"id": "x", "status": "confirmed", "summary": "Bookable hours", "start": {"dateTime": "2026-03-23T10:00:00+01:00"},
          "end": {"dateTime": "2026-03-23T11:00:00+01:00"}, "extendedProperties": {"private": {b.MARKER: "1"}}}
    assert not b.is_hours_event(ev)
    assert b.is_hours_event({**ev, "extendedProperties": {}, "summary": "  bookable HOURS "})
    assert not b.is_hours_event({**ev, "extendedProperties": {}, "start": {"date": "2026-03-23"}})  # all-day: ignored


def test_my_bookings_lists_only_this_visitors_upcoming_bookings():
    cal = FakeCalendar()
    day = (NOW + timedelta(days=3)).date().isoformat()
    slots = booker(cal).slots(day, day)
    first = slots["days"][0]["times"][0] if slots.get("days") else None
    assert first, slots
    mine = booker(cal).book(day, first, "Ana", "ana@example.com")
    assert mine["booked"]
    assert booker(cal).mine() == {"status": "ok", "bookings": [mine | {"status": "booked"}]}
    assert booker(cal, visitor="someone-else").mine() == {"status": "ok", "bookings": []}
    booker(cal).cancel(mine["booking_id"])
    assert booker(cal).mine()["bookings"] == []


def test_my_bookings_needs_visitor_and_reports_calendar_errors():
    cal = FakeCalendar()
    assert booker(cal, visitor="").mine()["status"] == "error"
    cal.fail = b.CalendarUnavailable("down")
    assert booker(cal).mine()["status"] == "error"
