# Save-lead access and rate limit

Same mechanism as the booking service.

- Every request except the `GET /sse` health check needs `X-Api-Key`. Compared in constant time.
- Keys live in the `unibot-<env>-secrets` bundle in Secret Manager: `SAVE_LEAD_MCP_API_KEYS` (comma separated) or
  any `<CLIENT>_SAVE_LEAD_MCP_API_KEY` (what Unibot resolves for `gsm://SAVE_LEAD_MCP_API_KEY`). Bundle is cached
  5 minutes; an unknown key triggers one re-read, so a new key works at once and rotation needs no redeploy.
- Fail closed: no key configured means the service does not start; if it loses the key while running it answers 503.
- Refusals: 401 (missing or wrong key), 503 (no key configured).
- Rate limit: `SAVE_LEAD_RATE_LIMIT` emails (default 10) per `SAVE_LEAD_RATE_WINDOW_SECONDS` (default 600) per
  instance, in memory. Over the limit the tool answers `rate_limited` and sends nothing. Invalid contacts do not count.
  Worst case overall is the limit times the Cloud Run max instances for the environment.
