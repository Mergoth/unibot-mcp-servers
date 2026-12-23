"""Setup check for a client's calendar: prints what is wrong (not shared, read-only, wrong ID, bad config).

  poetry run python scripts/check_calendar_setup.py --url https://.../mcp --calendar-id ID [--header X-Timezone=Europe/Madrid ...]
"""
import argparse
import asyncio
import json
import os
import sys

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--calendar-id", required=True)
    ap.add_argument("--api-key", default=os.getenv("CALENDAR_MCP_API_KEY", ""), help="X-Api-Key (or env CALENDAR_MCP_API_KEY)")
    ap.add_argument("--header", action="append", default=[], help="extra config header, NAME=VALUE")
    a = ap.parse_args()
    headers = {"X-Api-Key": a.api_key, "X-Calendar-Id": a.calendar_id, **dict(h.split("=", 1) for h in a.header)}
    try:
        async with Client(StreamableHttpTransport(url=a.url, headers=headers)) as c:
            res = await c.call_tool("check_setup", {})
    except Exception as e:  # config errors come back as tool errors
        print(f"PROBLEM: {e}")
        return 1
    data = res.structured_content or json.loads(res.content[0].text)
    print(f"service account: {data['service_account']}\ncalendar: {data['calendar_id']}")
    for c in data["checks"]:
        print(f"  [{'ok' if c['ok'] else 'FAIL'}] {c['check']}" + (f": {c['fix']}" if c.get("fix") else ""))
    print("READY" if data["ok"] else "NOT READY")
    return 0 if data["ok"] else 1


sys.exit(asyncio.run(main()))
