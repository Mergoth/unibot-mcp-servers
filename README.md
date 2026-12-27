# UniBot MCP Servers

This repository contains a collection of Model Context Protocol (MCP) servers for the UniBot project.

## Project Structure

- `src/unibot_mcp_servers/servers/`: Contains the individual MCP server implementations.
- `tests/`: Unit and integration tests for the servers.

## Getting Started

### Prerequisites

- **Python 3.11+**
- **Poetry**

### Installation

```bash
cd ~/work/unibot-mcp-servers
poetry install
```

### Running Locally (for testing)

The Google Calendar server runs as a stateless streamable-HTTP app; run it locally like this:

```bash
(cd mcp-servers/google-calendar && python main.py)   # /mcp on :8080 (needs GOOGLE_CALENDAR_SA_KEY and GOOGLE_CALENDAR_MCP_API_KEYS)
```

## Available Servers

### 1. Echo Server (`echo_server.py`)
A simple server that provides an `echo` tool and an `echo://` resource. Useful for testing connectivity.

### 2. Google Calendar Server (Standalone)
`mcp-servers/google-calendar/` (FastMCP, Cloud Run, stateless streamable-http at `/mcp`).
Visitor-facing booking for website agents: `get_available_slots`, `book_slot`, `reschedule_booking`, `cancel_booking`, plus read-only `my_bookings` (lets the agent check what really happened after a timeout).
The client shares a calendar with our service account (no OAuth); calendar ID, timezone, slot length, buffer and
notice come from per-agent headers. The bookable hours are `Bookable hours` events in the calendar itself (owner edits them in Google Calendar, no deploy). See [docs/google-calendar-booking.md](docs/google-calendar-booking.md) for setup, limits and tests.

The old raw calendar tools (and `X-Service-Account-Key`, `/sse`) were removed: nothing used them (checked TEST and PROD config and logs).
