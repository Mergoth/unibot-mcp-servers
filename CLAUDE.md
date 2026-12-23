# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
poetry install

# Run tests
poetry run pytest

# Run a single test file
poetry run pytest tests/test_google_calendar_mcp.py

# Run a single test
poetry run pytest tests/test_echo_server.py::test_echo_tool

# Run Google Calendar server locally (streamable HTTP on :8080, needs GOOGLE_CALENDAR_SA_KEY + GOOGLE_CALENDAR_MCP_API_KEYS)
(cd mcp-servers/google-calendar && python main.py)

# Run Google Calendar server locally (stdio)
fastmcp run mcp-servers/google-calendar/main.py:mcp --transport stdio
```

## Architecture

This is a Python monorepo (Poetry) containing MCP servers for the UniBot project, managed via a single `pyproject.toml`. Python source lives under `src/unibot_mcp_servers/`, standalone servers live under `mcp-servers/<server-name>/`.

### Two Server Patterns

**Standard MCP SDK (stdio)** — `src/unibot_mcp_servers/servers/echo_server.py`
- Uses the `mcp` Python SDK with stdio transport
- Intended for local/testing use
- Handlers are exported as standalone async functions (`list_resources()`, `call_tool()`, etc.) alongside the decorated versions — this is required for unit testability

**FastMCP (streamable HTTP / Cloud Run)** — `mcp-servers/google-calendar/main.py` + `booking.py`
- Visitor booking tools (`get_available_slots`, `book_slot`, `reschedule_booking`, `cancel_booking`, `check_setup`), stateless `/mcp` on port 8080, run with `python main.py`
- `BookingMiddleware` requires `X-Api-Key` (fail-closed) and builds per-request config from `X-Calendar-Id` etc. headers; visitor identity comes from `X-Unibot-User-Id`
- Logic is pure and unit-tested in `booking.py` (see `docs/google-calendar-booking.md`)

### Infrastructure

Terraform under `infra/terraform/` deploys Cloud Run services to GCP:
- `infra/terraform/modules/` — reusable `cloudrun` and `iam` modules
- `infra/terraform/envs/test/` and `envs/prod/` — environment-specific configs
- State stored in GCS bucket `unibot-terraform-state-bucket`
- Cloud Run services are publicly accessible; security is enforced by the mandatory auth header

### CI/CD

`.github/workflows/ci.yml`:
- `development` branch → runs tests + deploys to TEST (image tag `dev-<sha>`)
- `main` branch → runs tests + deploys to PROD (image tags `<sha>` and `latest`)
- Deployment: builds Docker image → pushes to GCR → runs `terraform apply`

### Adding a New Server

Per `PROJECT_SPEC.md`:
1. Place the server in `mcp-servers/<server-name>/main.py` with its own `Dockerfile`
2. Follow the `unibot-<name>-server` naming convention for the MCP server name
3. Export logic handlers as standalone async functions for unit testability
4. Use Pydantic models for tool input validation
5. Add a new Terraform environment config and CI/CD step for deployment
