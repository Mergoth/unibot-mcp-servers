"""
E2E smoke tests for the Save Lead MCP server.

Locally (auto-starts server):
  poetry run pytest tests/test_smoke_save_lead.py -v

Against a deployed server:
  MCP_SERVER_URL=https://...run.app/sse poetry run pytest tests/test_smoke_save_lead.py -v
"""

import os
import json
import httpx
import pytest
import socket
import subprocess
import time
from pathlib import Path
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

# Access: X-Api-Key. Against a deployed server the key comes from SAVE_LEAD_MCP_API_KEY or, when SMOKE_BUNDLE names a
# secrets bundle (CI on TEST), from that bundle. Without a key (CI on PROD) only the "refused" tests run.
# Locally a throwaway key is given to the server it starts.


def _bundle_key():
    name = os.getenv("SMOKE_BUNDLE")
    if not name:
        return None
    out = subprocess.run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={name}"],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        return None
    data = json.loads(out.stdout)
    keys = [v for k, v in data.items() if k.endswith("_SAVE_LEAD_MCP_API_KEY") and v]
    return keys[0] if keys else None


REMOTE = bool(os.getenv("MCP_SERVER_URL")) and "google-calendar" not in os.getenv("MCP_SERVER_URL", "")
API_KEY = (os.getenv("SAVE_LEAD_MCP_API_KEY") or _bundle_key()) if REMOTE else "smoke-local-key"
needs_key = pytest.mark.skipif(not API_KEY, reason="no API key available for this server")

PROJECT_ROOT = Path(__file__).parent.parent
LOCAL_PORT = 8091


def _wait_for_port(host: str, port: int, timeout: float = 20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.25)
    raise TimeoutError(f"Server did not become available on {host}:{port} within {timeout}s")


@pytest.fixture(scope="session")
def save_lead_server_url():
    """Return the Save Lead MCP SSE endpoint URL."""
    url = os.getenv("MCP_SERVER_URL")
    if url and "google-calendar" not in url:
        yield url
        return

    # Start local uvicorn server
    proc = subprocess.Popen(
        [
            "poetry", "run", "python", "mcp-servers/save-lead/main.py"
        ],
        env={**os.environ, "PORT": str(LOCAL_PORT), "SAVE_LEAD_MCP_API_KEYS": "smoke-local-key"},
        cwd=PROJECT_ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_port("localhost", LOCAL_PORT)
        yield f"http://localhost:{LOCAL_PORT}/sse"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def _http(key=API_KEY):
    return httpx.AsyncClient(headers={"X-Api-Key": key} if key else {}, timeout=30)


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "wrong-key"])
async def test_call_without_or_with_wrong_key_is_refused(save_lead_server_url, key):
    url = save_lead_server_url.replace("/sse", "") + "/mcp"
    headers = {**ACCEPT, **({"X-Api-Key": key} if key else {})}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(url, json=INIT, headers=headers)
    assert r.status_code == 401


@needs_key
@pytest.mark.asyncio
async def test_tools_are_registered(save_lead_server_url):
    # Strip /sse for streamable_http_client
    base_url = save_lead_server_url.replace("/sse", "")
    async with streamable_http_client(base_url, http_client=_http()) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            assert "save_lead" in names, "Tool 'save_lead' not registered"


@needs_key
@pytest.mark.asyncio
async def test_call_tool_validation_error(save_lead_server_url):
    # Strip /sse for streamable_http_client
    base_url = save_lead_server_url.replace("/sse", "")
    async with streamable_http_client(base_url, http_client=_http()) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool("save_lead", {"contact": "invalid-contact"})
            assert len(result.content) == 1
            data = json.loads(result.content[0].text)
            assert data["status"] == "needs_contact"
