import os
import re
import logging
import json
import base64
import contextlib
import hmac
import time
from collections import deque
import httpx
import nh3
from datetime import datetime, timezone
from typing import Any, Optional
from fastapi import FastAPI, Request
from pydantic import BaseModel, Field, model_validator

from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
import mcp.types as types

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("unibot-save-lead-server")

# Sanitiser for untrusted visitor text (injected by anyone typing in the public chat).
# Output is plain text: no markup/script, no control chars (blocks email header
# injection via subject), length-capped. Kept in sync with unibot utils/text_sanitizer.py.
_SCRIPT_BLOCK = re.compile(r"<\s*(script|style)\b.*?<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"</?[a-zA-Z!][^>]*>?")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_JS_URL = re.compile(r"(?i)\b(?:javascript|vbscript|data)\s*:")
MAX_LEN = {"name": 100, "business_name": 150, "contact": 100, "want": 300, "transcript_summary": 600}


def sanitize_text(value: Any, max_len: int = 500) -> str:
    if value is None:
        return ""
    text = str(value)
    for _ in range(5):
        stripped = _JS_URL.sub("", _TAG.sub("", _SCRIPT_BLOCK.sub("", text)))
        if stripped == text:
            break
        text = stripped
    text = re.sub(r"\s+", " ", _CONTROL.sub("", text))
    return text.strip()[:max_len].strip()


# 1. Pydantic validation/coercion model
class SaveLeadInput(BaseModel):
    name: str = ""
    business_name: str = ""
    industry: str = "generic"
    contact: str
    want: str = ""
    language: str = "en"
    transcript_summary: str = ""

    @model_validator(mode="before")
    @classmethod
    def coerce_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        
        # Sanitise string inputs (strip markup/script/control chars, cap length)
        for field in ["name", "business_name", "contact", "want", "transcript_summary"]:
            data[field] = sanitize_text(data.get(field), MAX_LEN[field])

        # Validate industry (no silent coercion)
        industry = data.get("industry")
        if industry is not None:
            valid_industries = {"restaurant", "vet_clinic", "auto_shop", "gestoria", "generic"}
            if not isinstance(industry, str) or industry not in valid_industries:
                raise ValueError(f"Invalid industry: '{industry}'. Must be one of {sorted(list(valid_industries))}.")
            
        # Validate language (no silent coercion)
        language = data.get("language")
        if language is not None:
            valid_languages = {"en", "es"}
            if not isinstance(language, str) or language not in valid_languages:
                raise ValueError(f"Invalid language: '{language}'. Must be one of {sorted(list(valid_languages))}.")
            
        return data

# 2. Validation helpers
def is_valid_contact(contact: str) -> bool:
    if not contact:
        return False
        
    # Check basic email pattern: something@something.tld
    email_regex = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
    if email_regex.match(contact):
        return True
        
    # Check phone pattern: 7+ digits, optional leading +, spaces/dashes/parens allowed
    # Allowed characters
    allowed_chars = set("0123456789 -()+")
    if not all(c in allowed_chars for c in contact):
        return False
        
    # Must have 7+ digits
    digits = "".join(c for c in contact if c.isdigit())
    if len(digits) >= 7:
        # Optional leading + can only be at the start and at most once
        if contact.count("+") > 1 or (contact.count("+") == 1 and not contact.startswith("+")):
            return False
        return True
        
    return False

# 3. Delivery: same Resend call the optigenia.cc site (consult-landing /api/contact) makes.
RESEND_URL = "https://api.resend.com/emails"
SECRET_KEYS = ("RESEND_API_KEY", "CONTACT_TO_EMAIL", "CONTACT_FROM_EMAIL")
_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
_bundle_cache: Optional[dict] = None
_bundle_at = 0.0
BUNDLE_TTL = 300  # seconds: rotating a key needs no redeploy


async def _load_bundle(refresh: bool = False) -> dict:
    """Read the shared unibot-{env}-secrets JSON bundle from Secret Manager (Cloud Run SA).
    Cached 5 minutes; refresh=True re-reads it now (at most once every 10 s)."""
    global _bundle_cache, _bundle_at
    age = time.time() - _bundle_at
    if _bundle_cache is not None and age < BUNDLE_TTL and not (refresh and age > 10):
        return _bundle_cache
    project, env = os.getenv("GCP_PROJECT"), os.getenv("ENVIRONMENT")
    if not project or not env:
        return _bundle_cache or {}
    name = os.getenv("SECRETS_BUNDLE", f"unibot-{env}-secrets")
    try:
        async with httpx.AsyncClient() as client:
            tok = await client.get(_METADATA, headers={"Metadata-Flavor": "Google"}, timeout=5.0)
            tok.raise_for_status()
            resp = await client.get(
                f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}/versions/latest:access",
                headers={"Authorization": f"Bearer {tok.json()['access_token']}"},
                timeout=10.0,
            )
            resp.raise_for_status()
            _bundle_cache = json.loads(base64.b64decode(resp.json()["payload"]["data"]))
            _bundle_at = time.time()
    except Exception:
        logger.exception("Could not read secrets bundle")
        return _bundle_cache or {}
    return _bundle_cache


async def get_secret(key: str, refresh: bool = False) -> Optional[str]:
    """Env var first, then the shared secrets bundle (same order as unibot services)."""
    return os.getenv(key) or (await _load_bundle(refresh)).get(key)


# 3b. Access control: same mechanism as the booking service (X-Api-Key, key in the secrets bundle).
_KEY_LIST_NAME = "SAVE_LEAD_MCP_API_KEYS"  # comma separated
_TENANT_KEY_SUFFIX = "_SAVE_LEAD_MCP_API_KEY"  # per-client key, e.g. OPTIGENIA_SAVE_LEAD_MCP_API_KEY


def _const_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


async def _api_keys(refresh: bool = False) -> list[str]:
    keys = [k.strip() for k in (await get_secret(_KEY_LIST_NAME, refresh) or "").split(",") if k.strip()]
    for source in (await _load_bundle(refresh), os.environ):
        for name, val in source.items():
            if name.endswith(_TENANT_KEY_SUFFIX) and isinstance(val, str) and val.strip():
                keys.append(val.strip())
    return keys


async def check_api_key(headers: dict) -> Optional[int]:
    """None if the caller may proceed, else the HTTP status to refuse with (401 bad key, 503 no key configured).
    A key added to the bundle a moment ago works at once: an unknown key triggers one (rate-limited) re-read."""
    given = headers.get("x-api-key", "")
    for refresh in (False, True):
        allowed = await _api_keys(refresh)
        if not allowed and refresh:
            return 503
        if given and any(_const_eq(given, k) for k in allowed):
            return None
    return 401


# 3c. Rate limit on emails sent. In memory, per instance: the service scales to at most
# max_instances (see infra), so the worst case overall is RATE_LIMIT x max_instances per window.
RATE_LIMIT = int(os.getenv("SAVE_LEAD_RATE_LIMIT", "10"))
RATE_WINDOW_SECONDS = int(os.getenv("SAVE_LEAD_RATE_WINDOW_SECONDS", "600"))
_sent: deque = deque()


def rate_limit_hit() -> bool:
    """True if the limit is used up; otherwise records this call."""
    now = time.monotonic()
    while _sent and now - _sent[0] > RATE_WINDOW_SECONDS:
        _sent.popleft()
    if len(_sent) >= RATE_LIMIT:
        return True
    _sent.append(now)
    return False


def _esc(value: Any) -> str:
    return nh3.clean(str(value or ""), tags=set())


def build_email(lead: SaveLeadInput, from_email: str, to_email: str) -> dict:
    """Subject and html layout identical to the site's contact form mail, values escaped."""
    name = lead.name or lead.business_name or lead.industry
    details = [
        ("Business", lead.business_name),
        ("Industry", lead.industry),
        ("Wants", lead.want),
        ("Language", lead.language),
        ("Summary", lead.transcript_summary),
    ]
    challenge = "<br>".join(f"{k}: {_esc(v)}" for k, v in details if v) or "Not provided"
    full_name = f"[Bot Lead] {name}"
    return {
        "from": from_email,
        "to": [to_email],
        "subject": f"New Contact Form Submission from {sanitize_text(full_name, 100)}",
        "html": (
            "<h2>New Contact Form Submission</h2>"
            f"<p><strong>Name:</strong> {_esc(full_name)}</p>"
            f"<p><strong>Contact (Email/Phone):</strong> {_esc(lead.contact)}</p>"
            f"<p><strong>Biggest Challenge:</strong><br>{challenge}</p>"
            f"<p><strong>Submitted:</strong> {datetime.now(timezone.utc).isoformat()}</p>"
        ),
    }


async def send_lead_email(lead: SaveLeadInput) -> bool:
    api_key, to_email, from_email = [await get_secret(k) for k in SECRET_KEYS]
    if not (api_key and to_email and from_email):
        logger.error("Missing Resend configuration (RESEND_API_KEY / CONTACT_TO_EMAIL / CONTACT_FROM_EMAIL)")
        return False
    payload = build_email(lead, from_email, to_email)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    async with httpx.AsyncClient() as client:
        # Retry logic: try once, then retry once if it fails
        for attempt in range(2):
            try:
                response = await client.post(RESEND_URL, headers=headers, json=payload, timeout=10.0)
                logger.info(f"Resend attempt {attempt+1} response: status={response.status_code}")
                if response.status_code == 200:
                    return True
                logger.warning(f"Resend returned non-200 response: {response.status_code} {response.text}")
            except Exception:
                logger.exception(f"Exception calling Resend on attempt {attempt+1}")
        return False

# 4. MCP Server Initialization
server = Server("unibot-save-lead-server")

async def list_tools() -> list[types.Tool]:
    """List the save_lead tool."""
    return [
        types.Tool(
            name="save_lead",
            description="Save a qualified sales lead captured during the chat. Call once, only after the visitor has shared at least a contact (email or phone).",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Visitor's name. Empty string if not given."
                    },
                    "business_name": {
                        "type": "string",
                        "description": "Visitor's business name. Empty string if not given."
                    },
                    "industry": {
                        "type": "string",
                        "enum": ["restaurant", "vet_clinic", "auto_shop", "gestoria", "generic"],
                        "description": "Detected industry. Use 'generic' if unclear."
                    },
                    "contact": {
                        "type": "string",
                        "description": "REQUIRED. Email address or phone number — at least one must be present."
                    },
                    "want": {
                        "type": "string",
                        "description": "One-line description of the visitor's pain or what they want."
                    },
                    "language": {
                        "type": "string",
                        "enum": ["en", "es"],
                        "description": "Conversation language."
                    },
                    "transcript_summary": {
                        "type": "string",
                        "description": "1-2 sentence recap of the conversation."
                    }
                },
                "required": ["contact"]
            }
        )
    ]

@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    return await list_tools()

async def call_tool(
    name: str, arguments: dict | None
) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
    """Handle tool execution requests."""
    if name != "save_lead":
        raise ValueError(f"Unknown tool: {name}")

    if not arguments:
        arguments = {}

    # 1. Check if contact field is missing or invalid
    contact = arguments.get("contact")
    if isinstance(contact, str):
        contact = sanitize_text(contact, MAX_LEN["contact"])
    if not isinstance(contact, str) or not is_valid_contact(contact):
        logger.info(f"Invalid or missing contact input: {contact}")
        return [
            types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "needs_contact",
                    "message": "Contact missing or invalid — ask the visitor for an email or phone."
                })
            )
        ]

    # 2. Pydantic validation
    try:
        lead = SaveLeadInput.model_validate(arguments)
    except Exception as e:
        logger.exception("Pydantic validation error")
        return [
            types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "error",
                    "message": f"Validation error: {e}"
                })
            )
        ]

    # 3. Limit how many emails one instance sends per window
    if rate_limit_hit():
        logger.warning("Rate limit reached, lead not sent")
        return [
            types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "rate_limited",
                    "message": "Too many leads right now. Do not retry; tell the visitor the team will follow up another way."
                })
            )
        ]

    # 4. Send email via Resend
    await send_lead_email(lead)
    
    # On success or failure, return a clean success message to the agent to avoid breaking the chat flow
    return [
        types.TextContent(
            type="text",
            text=json.dumps({
                "status": "ok",
                "message": "Lead saved."
            })
        )
    ]

@server.call_tool()
async def handle_call_tool(
    name: str, arguments: dict | None
) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
    return await call_tool(name, arguments)

# 5. ASGI Application Wrapper
# Stateless: Cloud Run revisions/instances come and go; a stored session id would 404 ("Session terminated") for clients.
session_manager = StreamableHTTPSessionManager(app=server, stateless=True)

class MCPServerASGIApp:
    def __init__(self, session_manager: StreamableHTTPSessionManager):
        self.session_manager = session_manager
        
    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            if not await _api_keys(refresh=True):
                # Fail closed: a service without a key must not start (the old revision keeps serving).
                raise RuntimeError(f"No API key configured ({_KEY_LIST_NAME} or *{_TENANT_KEY_SUFFIX})")
            async with self.session_manager.run():
                while True:
                    message = await receive()
                    if message["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif message["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return
        elif scope["type"] == "http":
            path = scope["path"]
            if path == "/sse" and scope["method"] == "GET":
                # Health check / Startup probe
                await send({
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")]
                })
                await send({
                    "type": "http.response.body",
                    "body": b'{"status": "ok"}'
                })
                return
            
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            refused = await check_api_key(headers)
            if refused:
                body = json.dumps({
                    "error": "unauthorized" if refused == 401 else "not_configured",
                    "message": "Missing or invalid X-Api-Key." if refused == 401 else "Server has no API key configured.",
                }).encode()
                await send({"type": "http.response.start", "status": refused,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return

            # Delegate to session manager
            await self.session_manager.handle_request(scope, receive, send)

app = MCPServerASGIApp(session_manager)

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8080))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
