import sys
import os
import json
import pytest
import datetime
from unittest.mock import AsyncMock, MagicMock, patch

# Add the server directory to path to allow importing 'main'
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '../mcp-servers/save-lead')))

# Remove any previously cached 'main' module to prevent namespace clashing in pytest
sys.modules.pop("main", None)

import main
import mcp.types as types

@pytest.fixture(autouse=True)
def mock_env(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("CONTACT_TO_EMAIL", "consult@optigenia.cc")
    monkeypatch.setenv("CONTACT_FROM_EMAIL", "no-reply@optigenia.cc")
    monkeypatch.setattr(main, "_bundle_cache", None)
    monkeypatch.setenv("SAVE_LEAD_MCP_API_KEYS", "good-key")
    monkeypatch.setattr(main, "_sent", main.deque())
    monkeypatch.setattr(main, "RATE_LIMIT", 100)

@pytest.mark.asyncio
async def test_list_tools():
    """Verify that the save_lead tool is correctly listed and matches the JSON schema."""
    tools = await main.handle_list_tools()
    assert len(tools) == 1
    tool = tools[0]
    assert tool.name == "save_lead"
    assert "REQUIRED. Email address or phone number" in tool.inputSchema["properties"]["contact"]["description"]
    assert tool.inputSchema["required"] == ["contact"]

@pytest.mark.asyncio
async def test_validation_invalid_contact():
    """Verify that invalid contact strings are rejected and return needs_contact."""
    invalid_contacts = [
        "",
        "   ",
        "invalid_email",
        "invalid@email",
        "123456",        # Only 6 digits
        "+123456",       # Only 6 digits with leading plus
        "+1234567+",     # plus not at start
        "123-456",       # Only 6 digits with separator
        "abc-def-ghij",  # non-numeric characters for phone
    ]
    for contact in invalid_contacts:
        result = await main.handle_call_tool("save_lead", {"contact": contact})
        assert len(result) == 1
        data = json.loads(result[0].text)
        assert data["status"] == "needs_contact"
        assert "Contact missing or invalid" in data["message"]

@pytest.mark.asyncio
@patch("main.send_lead_email", new_callable=AsyncMock)
async def test_validation_valid_contact(mock_send_email):
    """Verify that valid emails and phone numbers are accepted and trigger email sending."""
    mock_send_email.return_value = True
    valid_contacts = [
        "test@example.com",
        "test.name+alias@domain.co.uk",
        "1234567",
        "+1234567",
        "+1 (234) 567-8901",
        " 123-4567 ",
        "(123) 456-7890",
    ]
    for contact in valid_contacts:
        mock_send_email.reset_mock()
        result = await main.handle_call_tool("save_lead", {"contact": contact})
        assert len(result) == 1
        data = json.loads(result[0].text)
        assert data["status"] == "ok"
        mock_send_email.assert_called_once()

@pytest.mark.asyncio
@patch("main.send_lead_email", new_callable=AsyncMock)
async def test_enum_validation(mock_send_email):
    """Verify that invalid enum values for industry and language fail validation."""
    mock_send_email.return_value = True
    
    # Test invalid industry and language
    arguments = {
        "contact": "test@example.com",
        "industry": "invalid_industry",
        "language": "invalid_lang",
    }
    result = await main.handle_call_tool("save_lead", arguments)
    assert len(result) == 1
    data = json.loads(result[0].text)
    assert data["status"] == "error"
    assert "Validation error" in data["message"]
    assert "industry" in data["message"] or "language" in data["message"]
    mock_send_email.assert_not_called()

@pytest.mark.asyncio
@patch("main.send_lead_email", new_callable=AsyncMock)
async def test_valid_enums_not_coerced(mock_send_email):
    """Verify that valid enum values for industry and language are preserved."""
    mock_send_email.return_value = True
    
    arguments = {
        "contact": "test@example.com",
        "industry": "vet_clinic",
        "language": "es",
        "name": "John Doe",
        "business_name": "VetCare",
    }
    result = await main.handle_call_tool("save_lead", arguments)
    assert len(result) == 1
    
    called_lead = mock_send_email.call_args[0][0]
    assert called_lead.industry == "vet_clinic"
    assert called_lead.language == "es"
    assert called_lead.name == "John Doe"
    assert called_lead.business_name == "VetCare"

@pytest.mark.asyncio
@patch("httpx.AsyncClient.post")
async def test_send_email_success(mock_post):
    """Verify successful email sending using mock HTTPX client."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.text = "Success"
    mock_post.return_value = mock_response
    
    lead = main.SaveLeadInput(
        contact="founder@example.com",
        name="Alice",
        business_name="Alice Corp",
        industry="restaurant"
    )
    
    success = await main.send_lead_email(lead)
    assert success is True
    mock_post.assert_called_once()
    
    # Inspect arguments passed to POST
    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.resend.com/emails"
    assert kwargs["headers"]["Authorization"] == "Bearer re_test"
    payload = kwargs["json"]
    assert payload["from"] == "no-reply@optigenia.cc"
    assert payload["to"] == ["consult@optigenia.cc"]
    assert payload["subject"] == "New Contact Form Submission from [Bot Lead] Alice"
    html = payload["html"]
    assert html.startswith("<h2>New Contact Form Submission</h2>")
    assert "<strong>Name:</strong> [Bot Lead] Alice</p>" in html
    assert "<strong>Contact (Email/Phone):</strong> founder@example.com</p>" in html
    assert "Alice Corp" in html and "restaurant" in html
    assert "<strong>Submitted:</strong>" in html


def test_email_html_escapes_values():
    lead = main.SaveLeadInput(contact="1234567890", name="a&b", want="x")
    lead.want = "<img src=x onerror=alert(1)>"
    html = main.build_email(lead, "f@x.cc", "t@x.cc")["html"]
    assert "<img" not in html and "onerror" not in html


@pytest.mark.asyncio
@patch("httpx.AsyncClient.post")
async def test_send_email_missing_config_fails_honestly(mock_post, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY")
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    assert await main.send_lead_email(main.SaveLeadInput(contact="1234567890")) is False
    mock_post.assert_not_called()


@pytest.mark.asyncio
async def test_secret_falls_back_to_bundle(monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY")
    monkeypatch.setattr(main, "_bundle_cache", {"RESEND_API_KEY": "re_bundle"})
    assert await main.get_secret("RESEND_API_KEY") == "re_bundle"

@pytest.mark.asyncio
@patch("httpx.AsyncClient.post")
async def test_send_email_retry_success(mock_post):
    """Verify that a failed first attempt retries and returns success on the second attempt."""
    mock_response_fail = MagicMock()
    mock_response_fail.status_code = 500
    mock_response_fail.text = "Internal Error"
    
    mock_response_success = MagicMock()
    mock_response_success.status_code = 200
    mock_response_success.text = "Success"
    
    # First call fails, second call succeeds
    mock_post.side_effect = [mock_response_fail, mock_response_success]
    
    lead = main.SaveLeadInput(
        contact="1234567890",
        industry="generic"
    )
    
    success = await main.send_lead_email(lead)
    assert success is True
    assert mock_post.call_count == 2

@pytest.mark.asyncio
@patch("httpx.AsyncClient.post")
async def test_send_email_absolute_failure(mock_post):
    """Verify that if all attempts fail, it returns False but does not throw."""
    mock_response_fail = MagicMock()
    mock_response_fail.status_code = 500
    mock_response_fail.text = "Internal Error"
    mock_post.return_value = mock_response_fail
    
    lead = main.SaveLeadInput(
        contact="1234567890",
        industry="generic"
    )
    
    success = await main.send_lead_email(lead)
    assert success is False
    assert mock_post.call_count == 2


@pytest.mark.asyncio
async def test_sanitises_html_script_and_control_chars_before_email():
    """Stored-XSS / header-injection payloads from the public chat are stripped (#242)."""
    sent = {}

    async def fake_send(lead):
        sent["lead"] = lead
        return True

    with patch.object(main, "send_lead_email", fake_send):
        result = await main.handle_call_tool("save_lead", {
            "name": "<b>Andrey</b>",
            "business_name": "Rogа\r\nBcc: evil@x.com",
            "contact": "andrey@example.com",
            "want": "shop <img src=x onerror=alert(1)>support",
            "transcript_summary": 'Interested. <script type="text/javascript">alert("x");</script>',
        })
    assert json.loads(result[0].text)["status"] == "ok"
    lead = sent["lead"]
    assert lead.name == "Andrey"
    assert "\n" not in lead.business_name and "\r" not in lead.business_name
    assert lead.want == "shop support"
    assert "<" not in lead.transcript_summary and "alert" not in lead.transcript_summary


@pytest.mark.asyncio
async def test_length_limits_and_markup_in_contact_rejected():
    sent = {}

    async def fake_send(lead):
        sent["lead"] = lead
        return True

    with patch.object(main, "send_lead_email", fake_send):
        await main.handle_call_tool("save_lead", {"contact": "a@b.co", "want": "x" * 5000, "transcript_summary": "y" * 5000})
        assert len(sent["lead"].want) <= 300 and len(sent["lead"].transcript_summary) <= 600
        sent.clear()
        bad = await main.handle_call_tool("save_lead", {"contact": "<script>alert(1)</script>@x.co"})
    assert json.loads(bad[0].text)["status"] == "needs_contact"
    assert "lead" not in sent


# --- Access control (shared key, same mechanism as the booking service) ---
from starlette.testclient import TestClient

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _app():
    """A fresh ASGI app per test (a session manager can only run once)."""
    return main.MCPServerASGIApp(main.StreamableHTTPSessionManager(app=main.server, stateless=True))


def _post(client, key=None):
    headers = dict(MCP_HEADERS)
    if key is not None:
        headers["X-Api-Key"] = key
    return client.post("/mcp", json=INIT, headers=headers)


def test_no_key_is_refused():
    with TestClient(_app()) as client:
        r = _post(client)
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized"


def test_wrong_key_is_refused():
    with TestClient(_app()) as client:
        assert _post(client, "bad-key").status_code == 401
        assert _post(client, "").status_code == 401


def test_right_key_is_served():
    with TestClient(_app()) as client:
        r = _post(client, "good-key")
    assert r.status_code == 200
    assert "serverInfo" in r.text


def test_tenant_key_from_bundle_is_served(monkeypatch):
    monkeypatch.delenv("SAVE_LEAD_MCP_API_KEYS")
    monkeypatch.setattr(main, "_bundle_cache", {"OPTIGENIA_SAVE_LEAD_MCP_API_KEY": "tenant-key", "RESEND_API_KEY": "x"})
    monkeypatch.setattr(main, "_bundle_at", main.time.time())
    with TestClient(_app()) as client:
        assert _post(client, "tenant-key").status_code == 200
        assert _post(client, "RESEND").status_code == 401


def test_health_check_stays_open():
    with TestClient(_app()) as client:
        assert client.get("/sse").status_code == 200


def test_service_will_not_start_without_a_key(monkeypatch):
    monkeypatch.delenv("SAVE_LEAD_MCP_API_KEYS")
    with pytest.raises(RuntimeError, match="No API key"):
        with TestClient(_app()):
            pass


@pytest.mark.asyncio
async def test_serve_time_refusal_when_key_missing(monkeypatch):
    monkeypatch.delenv("SAVE_LEAD_MCP_API_KEYS")
    assert await main.check_api_key({"x-api-key": "anything"}) == 503
    assert await main.check_api_key({}) == 503


def test_key_compare_is_constant_time():
    with patch("main.hmac.compare_digest", wraps=main.hmac.compare_digest) as cmp:
        assert main._const_eq("a", "a") and not main._const_eq("a", "b")
    assert cmp.call_count == 2


# --- Rate limit ---
@pytest.mark.asyncio
@patch("main.send_lead_email", new_callable=AsyncMock)
async def test_over_the_limit_is_refused_and_sends_nothing(mock_send, monkeypatch):
    monkeypatch.setattr(main, "RATE_LIMIT", 3)
    mock_send.return_value = True
    statuses = []
    for _ in range(5):
        res = await main.handle_call_tool("save_lead", {"contact": "test@example.com"})
        statuses.append(json.loads(res[0].text)["status"])
    assert statuses == ["ok", "ok", "ok", "rate_limited", "rate_limited"]
    assert mock_send.call_count == 3


@pytest.mark.asyncio
@patch("main.send_lead_email", new_callable=AsyncMock)
async def test_invalid_contacts_do_not_use_the_limit(mock_send):
    for _ in range(10):
        await main.handle_call_tool("save_lead", {"contact": "nope"})
    res = await main.handle_call_tool("save_lead", {"contact": "test@example.com"})
    assert json.loads(res[0].text)["status"] == "ok"


@pytest.mark.asyncio
@patch("main.send_lead_email", new_callable=AsyncMock)
async def test_limit_frees_up_after_the_window(mock_send, monkeypatch):
    monkeypatch.setattr(main, "RATE_LIMIT", 3)
    monkeypatch.setattr(main, "RATE_WINDOW_SECONDS", 0.05)
    for _ in range(3):
        await main.handle_call_tool("save_lead", {"contact": "test@example.com"})
    assert json.loads((await main.handle_call_tool("save_lead", {"contact": "test@example.com"}))[0].text)["status"] == "rate_limited"
    main.time.sleep(0.06)
    assert json.loads((await main.handle_call_tool("save_lead", {"contact": "test@example.com"}))[0].text)["status"] == "ok"
