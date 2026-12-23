# Email Priority Filter — IMAP Email to L2 Promotion

Task 18b of the Voice Context Architecture. Filters incoming IMAP emails and promotes only priority messages to L2 memory. Matches sender against known contacts and subject against priority keywords. Urgent matches also trigger TTS announcements via `dedup_announce` with persona LLM reformulation. Three filter modes: whitelist, blacklist, and hybrid. Keeps `sensor.ai_email_priority_count` equal to the unread priority emails in the mailbox.

## Services

| Service | Parameters | Returns | Description |
|---------|-----------|---------|-------------|
| `pyscript.email_promote_process` | `sender`, `subject`, `suppress_tts` | `{status, op, promoted, filter_result, reason, sender, subject, l2_key, count, tts_announced, llm_used, elapsed_ms, test_mode}` | Process an incoming email through the priority filter. Checks sender against known contacts, subject against keywords. Priority emails are written to L2. Urgent emails also get TTS via `dedup_announce`. `supports_response="only"` |
| `pyscript.email_refresh_count` | `force` (default `false`) | `{status, op, count, unread, elapsed_ms}` | Count the unread priority emails in the mailbox now and update the sensor. `status`: `ok`, `cached` (counted less than 30 s ago; `force` counts anyway), `unavailable` (mailbox not reached, the last number stays), `no_mailbox`, `disabled` or `test_mode`. `supports_response="optional"` |
| `pyscript.email_clear_count` | `current_count` | `{status, op, count_before, count, agent_claimed_count, count_verified, count_mismatch, elapsed_ms}` | Set the count to zero ("I've read my emails"). Unread emails that are already there no longer count, also after a restart; only later ones do. Also clears the count in L2 memory. Pyscript callers that read the result must pass `return_response=True` (AP-92); `email_reader` does. `supports_response="optional"` |

## Triggers

| Trigger | Function | Condition |
|---------|----------|-----------|
| `@time_trigger("startup")` | `email_promote_startup` | Initializes status sensor, runs IMAP health check after 30s delay, requests IMAP config entry reload for catch-up events, then counts the unread emails |
| State change of the `imap_sensor` | built at startup by `_count_trigger_factory` | Counts the unread emails 10 s later |
| `@time_trigger("cron(2 0 * * *)")` | `email_promote_midnight` | Counts the unread emails (without a mailbox, or after 5 failures in a row: sets the count to zero), runs IMAP health check |
| `@time_trigger("cron(*/30 * * * *)")` | `email_check_stale` | Every 30 minutes: flags email as stale if IMAP sensor hasn't changed within configurable timeout; counts again if the last attempt failed (at most 5 in a row) |

The IMAP steps (health check, startup catch-up reload, stale check, unread count) run only when `entity_config.yaml` `imap_sensor` names a sensor. Blank, the installer default, turns them off; email classification still runs.

## Unread Count

`sensor.ai_email_priority_count` is the number of emails that are unread in the mailbox right now, arrived in the last 7 days and pass the filter. Briefings, the hot context, the alarm and the dashboard all read it.

- **Source:** the mailbox itself, over a read-only connection (`select(readonly=True)`, `BODY.PEEK`) with the login of the IMAP entry behind `imap_sensor`. Nothing is marked as read. At most the 200 newest unread emails are looked at, and only sender, subject and arrival time. None of those are logged or stored by the count.
- **When:** 10 s after an arriving email, when the IMAP sensor changes, after a restart, just after midnight, and right before a briefing. One visit at a time.
- **Why not the IMAP sensor's own number:** it doesn't know the filter, and it can take up to half an hour to notice that an email was read.
- **Mailbox not reached:** the last number stays, new arrivals are added to it, and the half-hourly check tries again. After 5 failures in a row it stops trying until something else asks for a count, and midnight sets the count to zero.
- **No mailbox configured:** the count is a tally of the priority emails that came in since midnight.
- The identity gate doesn't apply to the number. It still applies to storing and announcing an email.

## Key Functions

- `_extract_sender_parts()` — Parses email sender field into (name, email) tuple. Handles "Name <email>", "<email>", and bare email formats.
- `_check_contacts()` — Matches sender email/domain against known contacts CSV. Supports exact email, domain match, and domain suffix match.
- `_check_keywords()` — Checks subject against built-in + custom priority keywords
- `_check_urgent()` — Checks subject against urgent keyword subset (triggers TTS)
- `_check_blocked_keywords()` — Checks subject against blocked keywords (blacklist/hybrid modes)
- `_is_priority()` — The filter decision (whitelist, blacklist, hybrid), shared by arriving emails and the unread count
- `_process_email()` — Core processing: identity gate, filter, L2 write, count, TTS announcement
- `_fetch_unread()` — Reads sender, subject and arrival time of the unread emails from the mailbox, read-only
- `_recount()` / `_recount_soon()` — Count and publish now / in 10 s, with all requests in between sharing one visit
- `_check_imap_health()` — Verifies IMAP sensor availability, creates persistent notification on failure

## State Dependencies

- `input_boolean.ai_email_promotion_enabled` — Kill switch
- `input_select.ai_email_filter_mode` — Filter mode: `whitelist`, `blacklist`, or `hybrid`
- `input_text.ai_email_known_contacts` — CSV of known contact emails/domains
- `input_text.ai_email_priority_keywords` — CSV of custom priority keywords
- `input_text.ai_email_blocked_senders` — CSV of blocked sender emails/domains (blacklist/hybrid)
- `input_text.ai_email_blocked_keywords` — CSV of blocked subject keywords (blacklist/hybrid)
- `input_boolean.ai_email_master_toggle` — Off: the mailbox isn't counted
- `sensor.ai_email_priority_count` — Unread priority emails (written here)
- `sensor.ai_email_last_priority` — Last priority email subject (written here)
- L2 `email_priority_cleared:{person}` — Time of the last "I've read my emails"
- `sensor.identity_confidence_{person}` — Identity confidence gate (suppressed below 70%, person resolved dynamically from IMAP sensor)
- `sensor.ai_llm_budget_remaining` — Budget gate for LLM reformulation
- `entity_config.yaml` `imap_sensor` — IMAP sensor watched by the health check, the stale check, the startup reload and the unread count (blank turns them off)

## Package Pairing

Pairs with `packages/ai_email_promotion.yaml` which defines all email filter helpers, the counter, the blocked lists, and the IMAP trigger automation. Also depends on `packages/ai_identity.yaml` for identity confidence and `packages/ai_llm_budget.yaml` for budget gating.

## Called By

- **email_priority_filter.yaml (automation)** — calls `email_promote_process` on `imap_content` event
- **email_follow_me.yaml (blueprint)** — may call with `suppress_tts="true"` when handling its own announcements
- **proactive_briefing.py** — calls `email_refresh_count` before it reads the count
- **email_reader.py** — calls `email_clear_count` for its `clear` mode

## Notes

- Privacy by design: only sender name and subject are stored in L2 -- email body is NEVER persisted.
- Identity gate: emails are suppressed entirely when identity confidence is below 70%, preventing email leaks when the wrong person is home.
- Three filter modes: `whitelist` (only known contacts + keywords), `blacklist` (everything except blocked), `hybrid` (blocked filtered first, then whitelist pass for the rest).
- Urgent TTS pipeline: dispatches to get the active agent's voice, runs the announcement text through `conversation.process` for persona reformulation (budget-gated at 20%), then sends via `dedup_announce` for deduplication.
- Built-in priority keywords include: shipping, delivery, appointment, urgent, invoice, confirmation, password reset, security alert, payment, receipt.
- Urgent keywords (TTS triggers): urgent, security alert, password reset, immediate.
- The `suppress_tts` parameter allows callers (like `email_follow_me`) to promote to L2 without triggering TTS when they handle announcements themselves.
- `sensor.ai_email_stale` carries an `imap_sensor` attribute naming the sensor it watches. The "Email Stale Reload" automation in `packages/ai_system_recovery.yaml` reads it to find the IMAP config entry to reload once the flag has been on for 15 minutes.
