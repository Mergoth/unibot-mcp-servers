"""
Live smoke test for the visitor booking tools against a REAL test calendar. Cleans up after itself.

Env (a value missing from the environment is read from the unibot-<env>-secrets bundle when SMOKE_BUNDLE is set,
which is how CI gets them):
  SMOKE_CALENDAR_ID        calendar shared with the service account (use the TEST calendar, never a client's)
  GOOGLE_CALENDAR_SA_KEY   Base64 service account JSON (also used to start a local server and to verify events)
  CALENDAR_MCP_API_KEY     X-Api-Key accepted by the server (default for the local server: a throwaway value)
  MCP_SERVER_URL           deployed server, e.g. https://google-calendar-mcp-test-....run.app/mcp
                           (default: starts a local server on :8091)
Without calendar and key only the "wrong API key is rejected" test runs (that is all PROD gets).

  SMOKE_CALENDAR_ID=... GOOGLE_CALENDAR_SA_KEY=$(base64 < key.json) poetry run pytest tests/test_smoke_calendar_booking.py -v
"""
import base64
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport


def _bundle():
    name = os.getenv("SMOKE_BUNDLE")
    if not name:
        return {}
    out = subprocess.run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={name}"],
                         capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout) if out.returncode == 0 else {}


_B = _bundle()
CAL_ID = os.getenv("SMOKE_CALENDAR_ID")
SA_KEY = os.getenv("GOOGLE_CALENDAR_SA_KEY") or _B.get("GOOGLE_CALENDAR_SA_KEY")
REMOTE_KEY = os.getenv("CALENDAR_MCP_API_KEY") or (_B.get("GOOGLE_CALENDAR_MCP_API_KEYS") or "").split(",")[0].strip()
PORT = 8091
ROOT = Path(__file__).parent.parent

live = pytest.mark.skipif(not (CAL_ID and SA_KEY), reason="SMOKE_CALENDAR_ID and GOOGLE_CALENDAR_SA_KEY required")

API_KEY = (REMOTE_KEY if os.getenv("MCP_SERVER_URL") else None) or "smoke-local-key"
HEADERS = {"X-Api-Key": API_KEY, "X-Calendar-Id": CAL_ID or "x@group.calendar.google.com", "X-Timezone": "Europe/Madrid",
           "X-Working-Hours": "mon-fri 10:00-18:00", "X-Slot-Minutes": "30", "X-Buffer-Minutes": "15", "X-Min-Notice-Hours": "12",
           "X-Max-Bookings-Per-Visitor": "1"}
RUN = str(int(time.time()))
ALICE = {"X-Unibot-User-Id": f"smoke-alice-{RUN}"}
BOB = {"X-Unibot-User-Id": f"smoke-bob-{RUN}"}


@pytest.fixture(scope="module")
def url():
    if os.getenv("MCP_SERVER_URL"):
        yield os.environ["MCP_SERVER_URL"]
        return
    env = {**os.environ, "PORT": str(PORT), "GOOGLE_CALENDAR_MCP_API_KEYS": API_KEY}
    if SA_KEY:
        env["GOOGLE_CALENDAR_SA_KEY"] = SA_KEY
    proc = subprocess.Popen([sys.executable, "main.py"], cwd=ROOT / "mcp-servers/google-calendar",
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(80):
            try:
                socket.create_connection(("localhost", PORT), timeout=1).close()
                break
            except OSError:
                time.sleep(0.25)
        yield f"http://localhost:{PORT}/mcp"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.fixture(scope="module")
def gcal():
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_info(
        json.loads(base64.b64decode(SA_KEY)), scopes=["https://www.googleapis.com/auth/calendar"])
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _client(url, who=ALICE, **extra):
    return Client(StreamableHttpTransport(url=url, headers={**HEADERS, **who, **extra}))


async def _call(client, tool, **args):
    res = await client.call_tool(tool, args)
    return res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)


@live
@pytest.mark.asyncio
async def test_booking_lifecycle_on_live_calendar(url, gcal):
    created: list[str] = []
    try:
        async with _client(url) as alice, _client(url, BOB) as bob:
            names = {t.name for t in await alice.list_tools()}
            assert names == {"get_available_slots", "book_slot", "reschedule_booking", "cancel_booking", "check_setup", "my_bookings"}  # no raw tools

            setup = await _call(alice, "check_setup")
            assert setup["ok"], setup

            slots = await _call(alice, "get_available_slots", date_from="2099-01-01")  # nothing there: far in future
            assert slots["status"] == "ok" and slots["timezone"] == "Europe/Madrid"
            slots = await _call(alice, "get_available_slots")
            assert slots["days"], "test calendar has no free slots in the next 7 days"
            day, times = slots["days"][-1]["date"], slots["days"][-1]["times"]
            at = times[len(times) // 2]

            r = await _call(alice, "book_slot", date=day, time=at, name="SMOKE TEST", contact="smoke@example.com", notes="automated, deletes itself")
            assert r["status"] == "booked", r
            bid = r["booking_id"]
            created.append(bid)

            ev = gcal.events().get(calendarId=CAL_ID, eventId=bid).execute()
            assert ev["status"] == "confirmed" and "attendees" not in ev and ev["summary"].startswith("Consultation: SMOKE TEST")

            # same visitor retry: same booking, no duplicate
            again = await _call(alice, "book_slot", date=day, time=at, name="SMOKE TEST", contact="smoke@example.com")
            assert again["booking_id"] == bid

            # per-visitor cap (1 here): a second booking is refused and says nothing else
            more = await _call(alice, "book_slot", date=day, time=[t for t in times if t != at][-1], name="SMOKE TEST", contact="smoke@example.com")
            assert more["status"] == "limit_reached" and bid not in json.dumps(more)

            # ANOTHER visitor typing Alice's exact name, contact and slot learns nothing: slot_taken, no reference
            other = await _call(bob, "book_slot", date=day, time=at, name="SMOKE TEST", contact="smoke@example.com")
            assert other["status"] == "slot_taken" and other["alternatives"] and bid not in json.dumps(other)
            assert at not in [t for d in other["alternatives"] if d["date"] == day for t in d["times"]]
            # ... and with another slot it is a fresh booking with its own reference, not Alice's
            bob_at = [t for t in times if abs(int(t[:2]) - int(at[:2])) >= 2][0]
            b = await _call(bob, "book_slot", date=day, time=bob_at, name="SMOKE TEST", contact="smoke@example.com")
            assert b["status"] == "booked" and b["booking_id"] != bid
            created.append(b["booking_id"])

            # Bob cannot change or cancel Alice's booking even holding the reference
            assert (await _call(bob, "cancel_booking", booking_id=bid))["status"] == "not_found"
            assert (await _call(bob, "reschedule_booking", booking_id=bid, date=day, time=bob_at))["status"] == "not_found"
            assert gcal.events().get(calendarId=CAL_ID, eventId=bid).execute()["status"] == "confirmed"
            assert (await _call(bob, "cancel_booking", booking_id=b["booking_id"]))["status"] == "cancelled"

            # slot is gone from availability
            after = await _call(alice, "get_available_slots", date_from=day, date_to=day)
            assert at not in (after["days"][0]["times"] if after["days"] else [])

            # guessing ids does not work
            assert (await _call(alice, "cancel_booking", booking_id="a" * 16))["status"] == "not_found"

            # reschedule to another free time, then cancel
            new_at = [t for t in times if t != at and abs(int(t[:2]) - int(at[:2])) >= 2][-1]
            moved = await _call(alice, "reschedule_booking", booking_id=bid, date=day, time=new_at)
            assert moved["status"] == "booked" and moved["time"] == new_at
            ev = gcal.events().get(calendarId=CAL_ID, eventId=bid).execute()
            assert new_at in ev["start"]["dateTime"][11:16]

            assert (await _call(alice, "cancel_booking", booking_id=bid))["status"] == "cancelled"
            assert gcal.events().get(calendarId=CAL_ID, eventId=bid).execute()["status"] == "cancelled"
    finally:
        for eid in created:  # belt and braces: remove anything this run left behind
            try:
                gcal.events().delete(calendarId=CAL_ID, eventId=eid).execute()
            except Exception:
                pass


@live
@pytest.mark.asyncio
async def test_no_visitor_identity_means_no_booking(url):
    async with Client(StreamableHttpTransport(url=url, headers=HEADERS)) as c:  # no X-Unibot-User-Id
        res = await _call(c, "book_slot", date="2099-01-05", time="10:00", name="X", contact="x@example.com")
        assert res["status"] == "error" and not res["booked"]
        assert (await _call(c, "cancel_booking", booking_id="a" * 16))["booked"] is False


@pytest.mark.asyncio
async def test_wrong_api_key_is_rejected(url):
    async with _client(url, **{"X-Api-Key": "wrong"}) as c:
        with pytest.raises(Exception, match="X-Api-Key|not configured"):
            await c.call_tool("get_available_slots", {})


@live
@pytest.mark.asyncio
async def test_setup_check_explains_wrong_calendar_id(url):
    async with _client(url, **{"X-Calendar-Id": "nobody@group.calendar.google.com"}) as c:
        res = await _call(c, "check_setup")
    assert not res["ok"] and "not found or not shared" in json.dumps(res)
