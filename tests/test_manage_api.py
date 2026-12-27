"""Unit tests for the Google Calendar management REST API (/manage/*) and bundle-suffix tenant keys."""
from __future__ import annotations

import base64
import json
import os
import sys
from unittest.mock import MagicMock

import httpx
import pytest
from googleapiclient.errors import HttpError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../mcp-servers/google-calendar")))
sys.modules.pop("main", None)

import main  # noqa: E402
import manage  # noqa: E402

SA_EMAIL = "google-calendar-mcp-test@mygcptestproject-258612.iam.gserviceaccount.com"
ADMIN_KEY = "super-secret-admin-key"
TENANT_KEY = "tenant-booking-key"


def _http_error(status: int, reason: str = "error") -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = reason
    return HttpError(resp, b'{"error": {"message": "fail"}}')


class _Exec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, num_retries: int = 0):
        return self._fn()


class FakeGoogleService:
    """In-memory Google Calendar v3 discovery service fake (no network)."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.calendars_store: dict[str, dict] = {}
        self.calendar_list: dict[str, dict] = {}
        self.subscribable: dict[str, dict] = {}
        self.acls: dict[str, list[dict]] = {}
        self.events_store: dict[str, list[dict]] = {}
        self.refuse_owner_status: int | None = None
        self._seq = 0

    def add_calendar(
        self,
        calendar_id: str,
        summary: str = "Clinic",
        tz: str = "Europe/Madrid",
        role: str = "owner",
        description: str = "Managed by Unibot booking calendar.",
        subscribed: bool = True,
        acl: list[dict] | None = None,
        events: list[dict] | None = None,
    ):
        self.calendars_store[calendar_id] = {
            "id": calendar_id,
            "summary": summary,
            "timeZone": tz,
            "description": description,
        }
        entry = {
            "id": calendar_id,
            "summary": summary,
            "timeZone": tz,
            "description": description,
            "accessRole": role,
        }
        if subscribed:
            self.calendar_list[calendar_id] = entry
        else:
            self.subscribable[calendar_id] = entry
        self.acls[calendar_id] = list(acl) if acl is not None else [
            {"id": f"user:{SA_EMAIL}", "role": role, "scope": {"type": "user", "value": SA_EMAIL}},
            {"id": f"user:{calendar_id}", "role": "owner", "scope": {"type": "user", "value": calendar_id}},
        ]
        self.events_store[calendar_id] = list(events or [])

    def calendars(self):
        svc = self

        class _Calendars:
            def insert(self, body: dict):
                def _do():
                    svc.calls.append(("calendars.insert", dict(body)))
                    svc._seq += 1
                    cid = f"cal-{svc._seq}@group.calendar.google.com"
                    cal = {
                        "id": cid,
                        "summary": body["summary"],
                        "timeZone": body["timeZone"],
                        "description": body.get("description", ""),
                    }
                    svc.calendars_store[cid] = cal
                    svc.calendar_list[cid] = {**cal, "accessRole": "owner"}
                    svc.acls[cid] = [
                        {"id": f"user:{SA_EMAIL}", "role": "owner", "scope": {"type": "user", "value": SA_EMAIL}},
                        {"id": f"user:{cid}", "role": "owner", "scope": {"type": "user", "value": cid}},
                    ]
                    svc.events_store[cid] = []
                    return dict(cal)

                return _Exec(_do)

            def get(self, calendarId: str):
                def _do():
                    svc.calls.append(("calendars.get", {"calendarId": calendarId}))
                    if calendarId not in svc.calendars_store:
                        raise _http_error(404, "Not Found")
                    return dict(svc.calendars_store[calendarId])

                return _Exec(_do)

            def delete(self, calendarId: str):
                def _do():
                    svc.calls.append(("calendars.delete", {"calendarId": calendarId}))
                    if calendarId not in svc.calendars_store:
                        raise _http_error(404, "Not Found")
                    svc.calendars_store.pop(calendarId, None)
                    svc.calendar_list.pop(calendarId, None)
                    svc.acls.pop(calendarId, None)
                    svc.events_store.pop(calendarId, None)
                    return {}

                return _Exec(_do)

        return _Calendars()

    def calendarList(self):
        svc = self

        class _CalendarList:
            def get(self, calendarId: str):
                def _do():
                    svc.calls.append(("calendarList.get", {"calendarId": calendarId}))
                    if calendarId not in svc.calendar_list:
                        raise _http_error(404, "Not Found")
                    return dict(svc.calendar_list[calendarId])

                return _Exec(_do)

            def insert(self, body: dict):
                def _do():
                    cid = body["id"]
                    svc.calls.append(("calendarList.insert", {"id": cid}))
                    if cid not in svc.subscribable:
                        raise _http_error(404, "Not Found")
                    svc.calendar_list[cid] = dict(svc.subscribable.pop(cid))
                    return dict(svc.calendar_list[cid])

                return _Exec(_do)

        return _CalendarList()

    def acl(self):
        svc = self

        class _Acl:
            def list(self, calendarId: str, pageToken=None):
                def _do():
                    svc.calls.append(("acl.list", {"calendarId": calendarId}))
                    if calendarId not in svc.acls:
                        raise _http_error(404, "Not Found")
                    return {"items": [dict(i) for i in svc.acls[calendarId]]}

                return _Exec(_do)

            def insert(self, calendarId: str, body: dict, sendNotifications: bool = False):
                def _do():
                    svc.calls.append((
                        "acl.insert",
                        {"calendarId": calendarId, "body": dict(body), "sendNotifications": sendNotifications},
                    ))
                    if body["role"] == "owner" and svc.refuse_owner_status is not None:
                        raise _http_error(svc.refuse_owner_status, "Forbidden")
                    email = body["scope"]["value"]
                    rule = {"id": f"user:{email}", "role": body["role"], "scope": dict(body["scope"])}
                    rules = svc.acls.setdefault(calendarId, [])
                    rules[:] = [r for r in rules if r["scope"]["value"].casefold() != email.casefold()]
                    rules.append(rule)
                    return dict(rule)

                return _Exec(_do)

            def delete(self, calendarId: str, ruleId: str):
                def _do():
                    svc.calls.append(("acl.delete", {"calendarId": calendarId, "ruleId": ruleId}))
                    rules = svc.acls.get(calendarId, [])
                    before = len(rules)
                    rules[:] = [r for r in rules if r["id"] != ruleId]
                    if len(rules) == before:
                        raise _http_error(404, "Not Found")
                    return {}

                return _Exec(_do)

        return _Acl()

    def events(self):
        svc = self

        class _Events:
            def list(self, calendarId: str, **kwargs):
                def _do():
                    svc.calls.append(("events.list", {"calendarId": calendarId, **kwargs}))
                    return {"items": list(svc.events_store.get(calendarId, []))}

                return _Exec(_do)

            def insert(self, calendarId: str, body: dict):
                def _do():
                    svc.calls.append(("events.insert", {"calendarId": calendarId, "body": dict(body)}))
                    ev = {"id": f"ev-{len(svc.events_store.get(calendarId, [])) + 1}", "status": "confirmed", **body}
                    svc.events_store.setdefault(calendarId, []).append(ev)
                    return dict(ev)

                return _Exec(_do)

        return _Events()


@pytest.fixture
def fake_env(monkeypatch):
    svc = FakeGoogleService()
    monkeypatch.setenv("GOOGLE_CALENDAR_ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("GOOGLE_CALENDAR_MCP_API_KEYS", TENANT_KEY)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    creds = MagicMock()
    creds.service_account_email = SA_EMAIL
    monkeypatch.setattr(main, "_server_credentials", lambda: creds)
    monkeypatch.setattr(main, "_build_service", lambda _creds: svc)
    return svc


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")


# --------------------------------------------------------------------------- auth tests

@pytest.mark.asyncio
async def test_manage_info_auth_and_response(fake_env):
    async with _client() as c:
        r_missing = await c.get("/manage/info")
        assert r_missing.status_code == 401
        assert r_missing.json()["error"] == "unauthorized"

        r_tenant = await c.get("/manage/info", headers={"X-Api-Key": TENANT_KEY})
        assert r_tenant.status_code == 401
        assert r_tenant.json()["error"] == "unauthorized"

        r_non_ascii = await c.get("/manage/info", headers=[(b"x-api-key", b"cl\xe9-invalide")])
        assert r_non_ascii.status_code == 401
        assert main._check_admin_key({"x-api-key": "cl\u00e9-invalide"})[0] == 401

        r_ok = await c.get("/manage/info", headers={"X-Api-Key": ADMIN_KEY})
        assert r_ok.status_code == 200
        assert r_ok.json() == {"service_account": SA_EMAIL}


@pytest.mark.asyncio
async def test_manage_returns_503_when_admin_key_not_configured(fake_env, monkeypatch):
    monkeypatch.delenv("GOOGLE_CALENDAR_ADMIN_API_KEY", raising=False)
    async with _client() as c:
        r = await c.get("/manage/info", headers={"X-Api-Key": ADMIN_KEY})
        assert r.status_code == 503


# --------------------------------------------------------------------------- POST /manage/calendars

@pytest.mark.asyncio
async def test_create_calendar_shares_owner_and_creates_hours(fake_env, caplog):
    async with _client() as c:
        r = await c.post(
            "/manage/calendars",
            headers={"X-Api-Key": ADMIN_KEY},
            json={
                "name": "Acme Clinic",
                "timezone": "Europe/Madrid",
                "share_with": ["alice@example.com", "bob@example.com"],
            },
        )
    assert r.status_code == 201
    data = r.json()
    cid = data["calendar_id"]
    expected_cid = base64.urlsafe_b64encode(cid.encode()).decode().rstrip("=")
    assert data["open_url"] == f"https://calendar.google.com/calendar/u/0?cid={expected_cid}"
    assert data["open_url"].startswith("https://calendar.google.com/calendar/u/0?cid=")
    assert data["name"] == "Acme Clinic"
    assert data["timezone"] == "Europe/Madrid"
    assert data["service_account"] == SA_EMAIL
    assert data["shared"] == [
        {"email": "alice@example.com", "role": "owner"},
        {"email": "bob@example.com", "role": "owner"},
    ]

    # Verify Google call sequence: calendars.insert -> acl.insert (owner, sendNotifications=True) -> events.insert ("Bookable hours")
    cal_inserts = [args for name, args in fake_env.calls if name == "calendars.insert"]
    assert len(cal_inserts) == 1
    assert cal_inserts[0]["description"].startswith("Managed by Unibot")

    acl_inserts = [args for name, args in fake_env.calls if name == "acl.insert"]
    assert len(acl_inserts) == 2
    assert all(a["body"]["role"] == "owner" and a["sendNotifications"] is True for a in acl_inserts)

    ev_inserts = [args for name, args in fake_env.calls if name == "events.insert"]
    assert len(ev_inserts) == 1
    assert ev_inserts[0]["body"]["summary"] == "Bookable hours"

    # No key material in response or logs
    raw_json = json.dumps(data).lower()
    for forbidden in ("key", "token", "private"):
        assert forbidden not in raw_json
    assert ADMIN_KEY not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 400])
async def test_create_calendar_retries_as_writer_when_owner_refused(fake_env, status_code):
    fake_env.refuse_owner_status = status_code
    async with _client() as c:
        r = await c.post(
            "/manage/calendars",
            headers={"X-Api-Key": ADMIN_KEY},
            json={
                "name": "Fallback Clinic",
                "timezone": "Europe/Madrid",
                "share_with": ["owner@gmail.com"],
            },
        )
    assert r.status_code == 201
    assert r.json()["shared"] == [{"email": "owner@gmail.com", "role": "writer"}]
    roles_tried = [args["body"]["role"] for name, args in fake_env.calls if name == "acl.insert"]
    assert roles_tried == ["owner", "writer"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"name": "Bad", "timezone": "Europe/Madrid", "share_with": ["not-an-email"]},
        {"name": "Bad", "timezone": "Europe/Madrid", "share_with": ["a b@example.com"]},
        {"name": "Bad", "timezone": "Europe/Madrid", "share_with": ["a@@example.com"]},
        {"name": "Bad", "timezone": "Europe/Madrid", "share_with": ["a" * 245 + "@example.com"]},
        {"name": "Bad", "timezone": "Mars/Olympus_Mons", "share_with": ["ok@example.com"]},
        {
            "name": "Bad",
            "timezone": "Europe/Madrid",
            "share_with": [f"u{i}@example.com" for i in range(6)],
        },
    ],
)
async def test_create_calendar_validation_400_makes_no_google_call(fake_env, payload):
    async with _client() as c:
        r = await c.post("/manage/calendars", headers={"X-Api-Key": ADMIN_KEY}, json=payload)
    assert r.status_code == 400
    assert fake_env.calls == []


# --------------------------------------------------------------------------- GET /manage/calendars/{id}

@pytest.mark.asyncio
async def test_get_calendar_unseen_returns_200_null_role_and_fix_text(fake_env):
    async with _client() as c:
        r = await c.get("/manage/calendars/missing@group.calendar.google.com", headers={"X-Api-Key": ADMIN_KEY})
    assert r.status_code == 200
    data = r.json()
    assert data["role"] is None
    assert data["managed"] is False
    assert data["access"] is None
    fixes = " ".join(ch.get("fix", "") for ch in data["checks"])
    assert "Calendar not found or not shared" in fixes


@pytest.mark.asyncio
async def test_get_calendar_writer_role_has_null_access_and_no_hours_created(fake_env):
    fake_env.add_calendar("shared@example.com", summary="Shared", role="writer", description="Client calendar")
    async with _client() as c:
        r = await c.get("/manage/calendars/shared@example.com", headers={"X-Api-Key": ADMIN_KEY})
    assert r.status_code == 200
    data = r.json()
    assert data["role"] == "writer"
    assert data["managed"] is False
    assert data["access"] is None
    assert not any(name == "events.insert" for name, _ in fake_env.calls)


@pytest.mark.asyncio
async def test_get_calendar_owner_role_lists_access(fake_env):
    fake_env.add_calendar("owned@group.calendar.google.com", summary="Owned", role="owner")
    async with _client() as c:
        r = await c.get("/manage/calendars/owned@group.calendar.google.com", headers={"X-Api-Key": ADMIN_KEY})
    assert r.status_code == 200
    data = r.json()
    assert data["role"] == "owner"
    assert data["managed"] is True
    assert isinstance(data["access"], list)
    assert any(a["email"] == SA_EMAIL for a in data["access"])


# --------------------------------------------------------------------------- access add/remove

@pytest.mark.asyncio
async def test_access_add_and_remove_guards_and_happy_path(fake_env):
    fake_env.add_calendar("writer-cal@example.com", role="writer")
    fake_env.add_calendar("owned-cal@group.calendar.google.com", role="owner")

    async with _client() as c:
        # Non-owned calendar -> 409 not_managed
        r_add_nm = await c.post(
            "/manage/calendars/writer-cal@example.com/access",
            headers={"X-Api-Key": ADMIN_KEY},
            json={"email": "alice@example.com", "role": "writer"},
        )
        assert r_add_nm.status_code == 409
        assert r_add_nm.json()["error"] == "not_managed"

        r_del_nm = await c.delete(
            "/manage/calendars/writer-cal@example.com/access/alice@example.com",
            headers={"X-Api-Key": ADMIN_KEY},
        )
        assert r_del_nm.status_code == 409
        assert r_del_nm.json()["error"] == "not_managed"

        # Protected rows on owned calendar -> 409 protected
        r_prot_sa = await c.delete(
            f"/manage/calendars/owned-cal@group.calendar.google.com/access/{SA_EMAIL}",
            headers={"X-Api-Key": ADMIN_KEY},
        )
        assert r_prot_sa.status_code == 409
        assert r_prot_sa.json()["error"] == "protected"

        r_prot_self = await c.delete(
            "/manage/calendars/owned-cal@group.calendar.google.com/access/owned-cal@group.calendar.google.com",
            headers={"X-Api-Key": ADMIN_KEY},
        )
        assert r_prot_self.status_code == 409
        assert r_prot_self.json()["error"] == "protected"

        # Add then remove normal user on owned calendar
        r_add = await c.post(
            "/manage/calendars/owned-cal@group.calendar.google.com/access",
            headers={"X-Api-Key": ADMIN_KEY},
            json={"email": "alice@example.com", "role": "writer"},
        )
        assert r_add.status_code == 200
        assert any(a["email"] == "alice@example.com" and a["role"] == "writer" for a in r_add.json()["access"])

        r_del = await c.delete(
            "/manage/calendars/owned-cal@group.calendar.google.com/access/alice@example.com",
            headers={"X-Api-Key": ADMIN_KEY},
        )
        assert r_del.status_code == 200
        assert not any(a["email"] == "alice@example.com" for a in r_del.json()["access"])


# --------------------------------------------------------------------------- DELETE /manage/calendars/{id}

@pytest.mark.asyncio
async def test_delete_calendar_requires_managed_prefix_and_ownership(fake_env):
    fake_env.add_calendar("unmanaged@group.calendar.google.com", role="owner", description="Personal calendar")
    fake_env.add_calendar("managed@group.calendar.google.com", role="owner", description="Managed by Unibot test")

    async with _client() as c:
        r_refused = await c.delete("/manage/calendars/unmanaged@group.calendar.google.com", headers={"X-Api-Key": ADMIN_KEY})
        assert r_refused.status_code == 409
        assert "unmanaged@group.calendar.google.com" in fake_env.calendars_store

        r_ok = await c.delete("/manage/calendars/managed@group.calendar.google.com", headers={"X-Api-Key": ADMIN_KEY})
        assert r_ok.status_code == 204
        assert "managed@group.calendar.google.com" not in fake_env.calendars_store


# --------------------------------------------------------------------------- bundle-suffix tenant keys & admin isolation

def test_bundle_suffix_tenant_key_opens_booking_but_admin_key_does_not(monkeypatch):
    monkeypatch.delenv("GOOGLE_CALENDAR_MCP_API_KEYS", raising=False)
    monkeypatch.delenv("GOOGLE_CALENDAR_ADMIN_API_KEY", raising=False)
    bundle = {
        "ACME_CALENDAR_MCP_API_KEY": "acme-secret-key",
        "GOOGLE_CALENDAR_ADMIN_API_KEY": ADMIN_KEY,
    }
    monkeypatch.setattr(main, "_load_bundle", lambda refresh=False, missing_key=None: bundle)

    main._check_api_key({"x-api-key": "acme-secret-key"})

    with pytest.raises(Exception, match="X-Api-Key"):
        main._check_api_key({"x-api-key": ADMIN_KEY})
