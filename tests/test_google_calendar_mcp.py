import sys
import os
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '../mcp-servers/google-calendar')))

# Remove any previously cached 'main' module to prevent namespace clashing in pytest
sys.modules.pop("main", None)

import main


@pytest.mark.asyncio
async def test_only_booking_tools_are_exposed():
    names = {t.name for t in await main.mcp.list_tools()}
    assert names == {"get_available_slots", "book_slot", "reschedule_booking", "cancel_booking", "my_bookings", "check_setup"}


def test_no_legacy_surface_left():
    """Raw calendar tools, the caller-supplied service-account header and /sse are gone."""
    src = open(main.__file__).read()
    assert "x-service-account-key" not in src.lower() and "delete_calendar" not in src
    assert not [r for r in main.app.routes if getattr(r, "path", "") in ("/sse", "/messages/")]
    assert any(getattr(r, "path", "") == "/mcp" for r in main.app.routes)


def test_api_key_is_mandatory_and_fail_closed(monkeypatch):
    monkeypatch.delenv("GOOGLE_CALENDAR_MCP_API_KEYS", raising=False)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    with pytest.raises(Exception, match="not configured"):
        main._check_api_key({"x-api-key": "k"})  # fails closed when the server has no keys
    monkeypatch.setenv("GOOGLE_CALENDAR_MCP_API_KEYS", "old-key, new-key")
    main._check_api_key({"x-api-key": "new-key"})
    for bad in ({}, {"x-api-key": ""}, {"x-api-key": "nope"}):
        with pytest.raises(Exception, match="X-Api-Key"):
            main._check_api_key(bad)


def test_new_key_works_at_once_via_bundle_refresh(monkeypatch):
    """A key added to the bundle a moment ago is accepted: an unknown key triggers one re-read before rejecting."""
    monkeypatch.setattr(main, "_load_bundle_secret", lambda key, refresh=False: "new-key,old-key" if refresh else "old-key")
    main._check_api_key({"x-api-key": "new-key"})
    with pytest.raises(Exception, match="X-Api-Key"):
        main._check_api_key({"x-api-key": "never-added"})
