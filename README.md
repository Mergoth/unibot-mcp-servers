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

While deployed versions use HTTP SSE exclusively, you can run a server locally for testing purposes using the FastMCP CLI.

```bash
(cd mcp-servers/google-calendar && python main.py)   # /mcp and /sse on :8080 (booking mode needs GOOGLE_CALENDAR_SA_KEY)
```

## Available Servers

### 1. Echo Server (`echo_server.py`)
A simple server that provides an `echo` tool and an `echo://` resource. Useful for testing connectivity.

### 2. Google Calendar Server (Standalone)
`mcp-servers/google-calendar/` (FastMCP, Cloud Run, stateless streamable-http at `/mcp`, SSE kept at `/sse`).
Visitor-facing booking for website agents: `get_available_slots`, `book_slot`, `reschedule_booking`, `cancel_booking`.
The client shares a calendar with our service account (no OAuth); calendar ID, hours, timezone, slot length, buffer and
notice come from per-agent headers. See [docs/google-calendar-booking.md](docs/google-calendar-booking.md) for setup, limits and tests.

Callers that send their own service account key in `X-Service-Account-Key` (and no `X-Calendar-Id`) still get the original raw calendar tools.
