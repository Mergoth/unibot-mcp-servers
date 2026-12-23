"""
Live smoke test for the visitor booking tools against a REAL test calendar. Cleans up after itself.

Required env:
  SMOKE_CALENDAR_ID        calendar shared with the service account (use the TEST calendar, never a client's)
  GOOGLE_CALENDAR_SA_KEY   Base64 service account JSON (also used to start a local server and to verify events)
Optional:
  CALENDAR_MCP_API_KEY     X-Api-Key accepted by the server (default for the local server: a throwaway value)
  MCP_SERVER_URL           deployed server, e.g. https://google-calendar-mcp-test-....run.app/mcp
                           (default: starts a local server on :8091)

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

CAL_ID = os.getenv("SMOKE_CALENDAR_ID")
SA_KEY = os.getenv("GOOGLE_CALENDAR_SA_KEY")
PORT = 8091
ROOT = Path(__file__).parent.parent

pytestmark = pytest.mark.skipif(not (CAL_ID and SA_KEY), reason="SMOKE_CALENDAR_ID and GOOGLE_CALENDAR_SA_KEY required")

API_KEY = os.getenv("CALENDAR_MCP_API_KEY") or "smoke-local-key"
HEADERS = {"X-Api-Key": API_KEY, "X-Calendar-Id": CAL_ID or "", "X-Timezone": "Europe/Madrid", "X-Working-Hours": "mon-fri 10:00-18:00",
           "X-Slot-Minutes": "30", "X-Buffer-Minutes": "15", "X-Min-Notice-Hours": "12"}


@pytest.fixture(scope="module")
def url():
    if os.getenv("MCP_SERVER_URL"):
        yield os.environ["MCP_SERVER_URL"]
        return
    proc = subprocess.Popen([sys.executable, "main.py"], cwd=ROOT / "mcp-servers/google-calendar",
                            env={**os.environ, "PORT": str(PORT), "GOOGLE_CALENDAR_MCP_API_KEYS": API_KEY}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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


def _client(url):
    return Client(StreamableHttpTransport(url=url, headers=HEADERS))


async def _call(client, tool, **args):
    res = await client.call_tool(tool, args)
    return res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)


@pytest.mark.asyncio
async def test_booking_lifecycle_on_live_calendar(url, gcal):
    created: list[str] = []
    try:
        async with _client(url) as c:
            names = {t.name for t in await c.list_tools()}
            assert {"get_available_slots", "book_slot", "reschedule_booking", "cancel_booking"} <= names
            assert "list_events" not in names and "delete_calendar" not in names  # raw tools are hidden

            setup = await _call(c, "check_setup")
            assert setup["ok"], setup

            slots = await _call(c, "get_available_slots", date_from="2099-01-01")  # nothing there: far in future
            assert slots["status"] == "ok" and slots["timezone"] == "Europe/Madrid"
            slots = await _call(c, "get_available_slots")
            assert slots["days"], "test calendar has no free slots in the next 7 days"
            day, times = slots["days"][-1]["date"], slots["days"][-1]["times"]
            at = times[len(times) // 2]
            assert "PRIVATE" not in json.dumps(slots)

            r = await _call(c, "book_slot", date=day, time=at, name="SMOKE TEST", contact="smoke@example.com", notes="automated, deletes itself")
            assert r["status"] == "booked", r
            bid = r["booking_id"]
            created.append(bid)

            ev = gcal.events().get(calendarId=CAL_ID, eventId=bid).execute()
            assert ev["status"] == "confirmed" and "attendees" not in ev and ev["summary"].startswith("Consultation: SMOKE TEST")

            # same visitor retry: same booking, no duplicate
            again = await _call(c, "book_slot", date=day, time=at, name="SMOKE TEST", contact="smoke@example.com")
            assert again["booking_id"] == bid

            # booking again with the same contact is refused (use reschedule instead) and leaks nothing
            dup = await _call(c, "book_slot", date=day, time=[t for t in times if t != at][-1], name="SMOKE TEST", contact="smoke@example.com")
            assert dup["status"] == "already_booked" and bid not in json.dumps(dup)

            # a different visitor asking for the same slot is turned down and offered others
            other = await _call(c, "book_slot", date=day, time=at, name="SMOKE TWO", contact="two@example.com")
            assert other["status"] == "slot_taken" and other["alternatives"]
            assert at not in [t for d in other["alternatives"] if d["date"] == day for t in d["times"]]

            # slot is gone from availability
            after = await _call(c, "get_available_slots", date_from=day, date_to=day)
            assert at not in (after["days"][0]["times"] if after["days"] else [])

            # guessing ids does not work
            assert (await _call(c, "cancel_booking", booking_id="a" * 16))["status"] == "not_found"

            # reschedule to another free time, then cancel
            new_at = [t for t in times if t != at and abs(int(t[:2]) - int(at[:2])) >= 2][0]
            moved = await _call(c, "reschedule_booking", booking_id=bid, date=day, time=new_at)
            assert moved["status"] == "booked" and moved["time"] == new_at
            ev = gcal.events().get(calendarId=CAL_ID, eventId=bid).execute()
            assert new_at in ev["start"]["dateTime"][11:16]

            assert (await _call(c, "cancel_booking", booking_id=bid))["status"] == "cancelled"
            assert gcal.events().get(calendarId=CAL_ID, eventId=bid).execute()["status"] == "cancelled"
    finally:
        for eid in created:  # belt and braces: remove anything this run left behind
            try:
                gcal.events().delete(calendarId=CAL_ID, eventId=eid).execute()
            except Exception:
                pass


@pytest.mark.asyncio
async def test_wrong_api_key_is_rejected(url):
    async with Client(StreamableHttpTransport(url=url, headers={**HEADERS, "X-Api-Key": "wrong"})) as c:
        with pytest.raises(Exception, match="X-Api-Key"):
            await c.call_tool("get_available_slots", {})


@pytest.mark.asyncio
async def test_setup_check_explains_wrong_calendar_id(url):
    async with Client(StreamableHttpTransport(url=url, headers={**HEADERS, "X-Calendar-Id": "nobody@group.calendar.google.com"})) as c:
        res = await _call(c, "check_setup")
    assert not res["ok"] and "not found or not shared" in json.dumps(res)
