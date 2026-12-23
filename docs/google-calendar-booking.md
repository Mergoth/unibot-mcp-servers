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
3. *Integrate calendar* > copy the **Calendar ID** and send it to us. Also tell us: working days and hours, timezone, slot length.

Everything already in that calendar blocks those times. Visitors never see titles, attendees or details of existing events.

## For us

1. Put the calendar in the agent's MCP server settings in unibot (`config/seed_*.yaml` or the admin API). The model never sees these values:

   ```yaml
   google-calendar:
     transport: streamable_http
     url: "https://google-calendar-mcp-<env>-....run.app/mcp"
     credentials_helper: "gsm"
     headers:
       X-Api-Key: "gsm://CALENDAR_MCP_API_KEY"   # tenant-scoped secret, same value as in the server's GOOGLE_CALENDAR_MCP_API_KEYS
       X-Calendar-Id: "<calendar id from the client>"
       X-Timezone: "Europe/Madrid"            # optional, default Europe/Madrid
       X-Working-Hours: "mon-fri 10:00-18:00" # optional; "mon-fri 09:00-13:00,15:00-18:00; sat 10:00-12:00"
       X-Slot-Minutes: "30"                   # optional, default 30
       X-Buffer-Minutes: "15"                 # optional, gap kept around every event, default 15
       X-Min-Notice-Hours: "12"               # optional, default 12
       X-Max-Days-Ahead: "60"                 # optional, default 60
       X-Event-Title: "Consultation"          # optional
   agent:
     disabled_tools: [check_setup]            # operator tool, not for visitors
   ```

2. Run the setup check (prints exactly what is wrong; never edits events):

   ```bash
   CALENDAR_MCP_API_KEY=... poetry run python scripts/check_calendar_setup.py --url https://google-calendar-mcp-<env>-....run.app/mcp --calendar-id "<id>"
   ```

   | Message | Meaning / fix |
   |---|---|
   | `Calendar not found or not shared` | Wrong ID, or not shared with the service account email. |
   | `read-only` | Shared as "See all event details"; change to **Make changes to events**. |
   | `Unknown timezone` / `Bad working hours` | Fix the header value. |

3. Add this block to the agent prompt (used on the Optigenia TEST agents `web_agent` / `web_test_es`). Chat history keeps only the agent's text, not tool results, so the agent shows the visitor a **booking reference** and uses it later to reschedule or cancel:

```
STAGE 4C — BOOK A CONSULTATION (tools: get_available_slots, book_slot, reschedule_booking, cancel_booking):
- Visitor wants a consultation/call/meeting → call get_available_slots (pass date_from/date_to if they name days). Offer at most 3 options. Times are in the business timezone returned as "timezone" (Madrid time): say so, and convert if the visitor is elsewhere.
- ALWAYS, before booking, send ONE confirmation message and wait for an explicit "yes", even if the visitor already gave every detail: date, time in business (Madrid) time (and in the visitor's time if they said they are elsewhere), name, contact (email OR phone). Never call book_slot before that yes. Only book a time you listed from get_available_slots; times the visitor names without a timezone are Madrid time unless they clearly say otherwise (then convert and confirm).
- Then call book_slot(date, time, name, contact, notes). Say it is booked ONLY if the result status is "booked"; restate date, time, timezone. Give the visitor the returned booking_id as their "Booking reference" (exact characters) and ask them to keep it.
- status slot_taken or invalid_slot → that time is gone: offer the alternatives from the result. status error → say the booking did not go through, offer to retry or optigenia.cc. NEVER claim a booking that did not return "booked".
- Change or cancel: ONLY via reschedule_booking / cancel_booking with the booking reference you gave earlier in this chat (re-read your earlier message; if you do not have it, ask the visitor for it). NEVER call book_slot again to move or change a booking; status already_booked means exactly that. Confirm before cancelling. Never reveal other people's bookings or why a time is busy.
- No invitation email is sent: the team sees the booking in their calendar. Do not promise an email.
After a booking, still offer save_lead if contact and pain are not captured yet.
```

## Behaviour and limits

- Conflicts are checked again right before and right after writing, so two visitors cannot take one slot. The same request retried returns the same booking, not a duplicate.
- Times are computed in the configured timezone, so daylight saving is handled by the calendar rules, not fixed offsets.
- Google calls time out after 10 s and are retried; if the booking cannot be confirmed the tool says `NOT booked`.
- Visitor name, contact and notes are saved as plain text in the event description (no HTML).
- A visitor can only change a booking whose `booking_id` they were given in the conversation; events the owner created are untouchable.
- **No invitations.** A service account cannot add attendees (or send invitation emails) unless the client's Google Workspace admin grants domain-wide delegation. So the visitor gets no calendar invite; the owner sees the event in the shared calendar. Send a confirmation by email/WhatsApp from the agent flow (e.g. Resend, as save-lead does) if the visitor needs one.
- Every booking-mode call needs `X-Api-Key` matching one of the comma-separated `GOOGLE_CALENDAR_MCP_API_KEYS` in the server's secret bundle (one key per client; rotate by adding the new one, switching the client, removing the old). Without it anyone who knew a calendar ID (a primary calendar's ID is the owner's email) could book through the public endpoint.
- The service account key lives in the `unibot-<env>-secrets` bundle as `GOOGLE_CALENDAR_SA_KEY` (Base64 JSON). Rotate: create a new key for the service account, upload, delete the old key.

## Legacy mode

Callers that send their own `X-Service-Account-Key` (Base64 service account JSON) and no `X-Calendar-Id` still get the original raw tools (`list_events`, `create_event`, ...). Do not use that for visitor-facing agents.
Endpoints: `/mcp` (streamable HTTP, stateless, preferred) and `/sse` (kept for existing clients).

## Tests

- `poetry run pytest tests/test_booking.py`: slots, daylight saving, conflicts, idempotency, ownership.
- Live smoke on the TEST calendar (books, checks, reschedules, cancels, cleans up):
  `SMOKE_CALENDAR_ID=... GOOGLE_CALENDAR_SA_KEY=<base64 key> [MCP_SERVER_URL=https://.../mcp] poetry run pytest tests/test_smoke_calendar_booking.py -v`
