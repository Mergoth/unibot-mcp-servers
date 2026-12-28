# Google Calendar booking: setup

Lets a Unibot agent tell website visitors when a consultation is possible, book it, and reschedule or cancel
it in the same conversation. No OAuth: the client **shares a calendar** with our service account.

Service account (one per environment, Cloud Run runtime identity of `google-calendar-mcp-<env>`):

| Env | Email to share with |
|---|---|
| TEST | `google-calendar-mcp-test@mygcptestproject-258612.iam.gserviceaccount.com` |
| PROD | `google-calendar-mcp-prod@mygcptestproject-258612.iam.gserviceaccount.com` |

## For the client (2 minutes)

1. Google Calendar > the calendar you want bookings in (a **dedicated calendar** is best: Settings > Add calendar > Create new) > *Settings and sharing*.
2. *Share with specific people* > add the service account email above > permission **Make changes to events** (not "See all event details").
3. *Integrate calendar* > copy the **Calendar ID** and send it to us. Also tell us: timezone, slot length.

**Bookable hours are set in the calendar, not in config.** A recurring event titled exactly `Bookable hours` (case ignored; must be a timed event, not all-day) marks when visitors may book. The setup script creates one once, Monday to Friday 10:00-18:00 in the business timezone, if the calendar has none; an existing one is never touched. The owner then changes hours in Google Calendar, and the next chat message sees it (no setup run, no deploy):
- change the time or days of the recurring event, or edit/move/delete a single day (holiday = delete that day);
- several such events are fine (e.g. a morning and an afternoon window, or Saturday mornings);
- the event is never busy time, and visitors cannot see, move or cancel it. Offered times = inside these events, minus every other event, with the slot length, buffer and minimum notice.
No `Bookable hours` event = no times are offered; the agent says online booking is not available and offers to take contact details, and `check_setup` reports it.

Everything else already in that calendar blocks those times. Visitors never see titles, attendees or details of existing events.

## For us (one command, about a minute)

The agent side lives in the unibot repo (`Mergoth/vlaid-unibot`): `scripts/setup_calendar_agent.py`. It needs the `gcloud` CLI logged in with access to Firestore and Secret Manager, nothing else.

```bash
python scripts/setup_calendar_agent.py --env test --tenant <tenant> --agent <agent> \
    --calendar-id "<id from the client>" \
    [--timezone Europe/Madrid] \
    [--slot-minutes 30] [--buffer-minutes 15] [--notice-hours 12] [--title "Consultation"] \
    [--max-per-visitor 2] [--max-upcoming 30] [--create-key]
```

It runs the setup check first. If the calendar is not ready (not shared, read-only, wrong ID) it prints what to fix and changes nothing. Otherwise it creates or updates the tenant's calendar MCP server entry, adds the booking prompt block to the agent (replacing an older copy), turns off the operator-only `check_setup` tool, and prints `READY`. Safe to re-run: the entry and the block are replaced, never duplicated. Settings you leave out use the server defaults. `--remove` undoes it. Changes apply on the next chat message, no redeploy.

Things to know:
- A tenant has one calendar (tool names would clash otherwise), so agents of one tenant share it. One tenant per client.
- `--create-key` makes the tenant's `<TENANT>_CALENDAR_MCP_API_KEY` in the secrets bundle and allows it on the server. Keep one key per client.
- The entry sends `X-Unibot-User-Id` (unibot's `forward_user_identity`), which ties each booking to the chat visitor.
- The entry it writes looks like this (the calendar is the only per-client value):

  ```yaml
  transport: streamable_http
  url: "https://google-calendar-mcp-<env>-....run.app/mcp"
  credentials_helper: "gsm"
  config: {forward_user_identity: true}
  headers:
    X-Api-Key: "gsm://CALENDAR_MCP_API_KEY"   # tenant-scoped secret, listed in the server's GOOGLE_CALENDAR_MCP_API_KEYS
    X-Calendar-Id: "<calendar id from the client>"
    X-Timezone: "Europe/Madrid"            # default Europe/Madrid
    X-Slot-Minutes: "30"                   # default 30
    X-Buffer-Minutes: "15"                 # gap kept around every event, default 15
    X-Min-Notice-Hours: "12"               # default 12
    X-Max-Days-Ahead: "60"                 # default 60
    X-Max-Bookings-Per-Visitor: "2"        # upcoming bookings one visitor may hold, default 2
    X-Max-Upcoming-Bookings: "30"          # whole calendar; at this point online booking stops, default 30
    X-Event-Title: "Consultation"
  ```

Check a calendar without changing anything:

```bash
CALENDAR_MCP_API_KEY=... poetry run python scripts/check_calendar_setup.py --url https://google-calendar-mcp-<env>-....run.app/mcp --calendar-id "<id>"
```

| Message | Meaning / fix |
|---|---|
| `Calendar not found or not shared` | Wrong ID, or not shared with the service account email. |
| `read-only` | Shared as "See all event details"; change to **Make changes to events**. |
| `Unknown timezone` | Fix the value. |
| `bookable hours` not ok | The calendar has no `Bookable hours` event: no times are offered until one exists (see below). |

The prompt block is `scripts/calendar_booking_prompt.txt` in the unibot repo: offer slots, confirm with an explicit yes before booking, rescheduling or cancelling, show the booking reference, never book again to change something, reveal nothing about anyone else.

## Behaviour and limits

- Conflicts are checked again right before and right after writing, so two visitors cannot take one slot. The same request retried returns the same booking, not a duplicate.
- Times are computed in the configured timezone, so daylight saving is handled by the calendar rules, not fixed offsets.
- Google calls time out after 10 s and are retried; if the booking cannot be confirmed the tool says `NOT booked`.
- Visitor name, contact and notes are saved as plain text in the event description (no HTML).
- **Visitors are anonymous and isolated.** Every booking is tied to the chat visitor (a hash of unibot's visitor id, never stored raw). Reschedule and cancel need the booking reference *and* the same visitor; for anyone else the answer is exactly "no such booking". The reference is also derived from the visitor, so typing somebody's name, email or phone (even with the exact slot) gives a different reference, never theirs, and says nothing about whether they have a booking. Events the owner created are untouchable. A chat without a visitor id cannot book.
- **Caps** so one visitor or a bot cannot fill the calendar: `X-Max-Bookings-Per-Visitor` (default 2) and `X-Max-Upcoming-Bookings` (default 30, whole calendar). Both answer `limit_reached` with no information about other people. A bot that rotates identities is stopped by the total cap; the owner then sees the calendar fill with obvious junk and can delete it.
- **No invitations.** A service account cannot add attendees (or send invitation emails) unless the client's Google Workspace admin grants domain-wide delegation. So the visitor gets no calendar invite; the owner sees the event in the shared calendar. Send a confirmation by email/WhatsApp from the agent flow (e.g. Resend, as save-lead does) if the visitor needs one.
- Every booking-mode call needs `X-Api-Key` matching either an entry in the comma-separated `GOOGLE_CALENDAR_MCP_API_KEYS` or any secret in the bundle whose name ends with `_CALENDAR_MCP_API_KEY` (one key per client; rotate by adding the new one, switching the client, removing the old). `GOOGLE_CALENDAR_ADMIN_API_KEY` is accepted only on `/manage/*` and never opens booking tools. Without it anyone who knew a calendar ID (a primary calendar's ID is the owner's email) could book through the public endpoint.
- The service account key lives in the `unibot-<env>-secrets` bundle as `GOOGLE_CALENDAR_SA_KEY` (Base64 JSON). Rotate: create a new key for the service account, upload, delete the old key.
- The management API key lives in the `unibot-<env>-secrets` bundle as `GOOGLE_CALENDAR_ADMIN_API_KEY` (required for `/manage/*`).

## Management API

REST endpoints under `/manage/*` let operators and the admin backend provision and inspect calendars without `gcloud`. Every request must send `X-Api-Key` equal to `GOOGLE_CALENDAR_ADMIN_API_KEY` (tenant booking keys return `401`; if no admin key is configured, returns `503`).

- `GET /manage/info` — returns `{"service_account": "<email>"}`.
- `POST /manage/calendars` — body `{"name", "timezone", "share_with": [email, ...]}` (at most 5 emails). Creates a secondary calendar (`description` starts with `Managed by Unibot`), shares each email as `owner` with `sendNotifications=true` (retrying as `writer` if Google refuses `owner`), creates the default Mon-Fri 10:00-18:00 `Bookable hours` event, and returns `201` with `calendar_id`, `open_url`, `shared`, and `checks`.
- `GET /manage/calendars/{calendar_id}?timezone=` — inspects the calendar and runs `check_setup` without creating hours. Returns `200` even when not found or not shared (`role: null`, `access: null`, fix instructions in `checks`). `access` is populated only when the service account owns the calendar.
- `POST /manage/calendars/{calendar_id}/access` — body `{"email", "role": "writer"|"owner"}`. Adds access and returns `{"access": [...]}` (`409 not_managed` unless owned by the service account).
- `DELETE /manage/calendars/{calendar_id}/access/{email}` — removes an ACL entry and returns `{"access": [...]}` (`409 protected` for the service account or the calendar's own row; `409 not_managed` unless owned).
- `DELETE /manage/calendars/{calendar_id}` — returns `204` only when the service account owns the calendar and its description starts with `Managed by Unibot` (else `409`).

## Tests

- `poetry run pytest tests/test_booking.py`: slots, daylight saving, conflicts, idempotency, ownership.
- Live smoke on the TEST calendar (books, checks, reschedules, cancels, cleans up):
  `SMOKE_CALENDAR_ID=... GOOGLE_CALENDAR_SA_KEY=<base64 key> [MCP_SERVER_URL=https://.../mcp] poetry run pytest tests/test_smoke_calendar_booking.py -v`
