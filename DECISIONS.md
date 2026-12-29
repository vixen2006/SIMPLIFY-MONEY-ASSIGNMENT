# Decision Log

Each entry records a choice that wasn't obvious, what the alternatives were,
and why this option was picked. Write entries in your own words.

---

## Entry 1 — Missed-instalment policy on scheduler resume

**Facts to record:**
- Three options were considered: catch up all missed instalments (A), skip all missed and resume from next future date (B), catch up most recent one only and skip the rest (modified B).
- Modified B was chosen: on resume, run only the most recent missed instalment per SIP at the current price; log all older missed dates as `skipped` with no charge.
- If the price source is down when the instalment falls due, it is held as `pending`. When the next due date arrives, the pending one is skipped and the new one is attempted.
- The demo "Advance one day" button moves the clock one day at a time, so three clicks produce three instalments.

---

## Entry 2 — Storing monetary values as TEXT in SQLite

**Facts to record:**
- SQLite has no DECIMAL type. Storing as REAL (float) would silently corrupt values like 333.33 (becomes 333.3299999...).
- Storing as TEXT preserves the exact string representation of the Python Decimal.
- All arithmetic happens in Python using the `decimal` module; SQLite only stores and retrieves the string.
- SUM() is never used in SQL for money; totals are computed in Python.

---

## Entry 3 — Idempotency key design (quote_key, purchase_key, sip_key)

**Facts to record:**
- Three separate keys are used: one for quotes, one for purchases, one for SIPs.
- The client (frontend) generates a UUID per action. If the same UUID is sent again (network retry, double-tap), the server returns the existing row unchanged.
- A second guard exists on purchases: `confirmed_at` is set atomically in the same transaction as the purchase INSERT. Two concurrent requests for the same quote can only succeed once — the second hits the `confirmed_at IS NOT NULL` check.
- Keys are never logged to the event file (only their existence is recorded).

---

## Entry 4 — Stateless chat (no server-side session)

**Facts to record:**
- The frontend holds the active `quote_id` between turns and sends it back when the user confirms.
- The server never stores a "pending chat context" — the quote row in the database is the only state that matters.
- A "confirm" message with no `quote_id` returns a friendly prompt to get a fresh quote rather than an error.
- This avoids session expiry, cleanup of abandoned sessions, and a second source of truth that could drift from what the frontend is showing.

---

## Entry 5 — LLM as classifier only, with local unsafe-pattern check

**Facts to record:**
- The LLM returns a JSON object with intent and extracted fields. It never touches the database or money logic.
- A regex-based unsafe-pattern check runs locally before the LLM call and again after. This means a jailbreak that convinces the LLM to return a non-unsafe intent still gets caught.
- If the LLM is unavailable or returns malformed JSON, the rules fallback is used automatically.
- The Groq key is optional; the app runs without it.

---

## Entry 6 — Single clock module (app/clock.py)

**Facts to record:**
- Everything that needs "today" imports `today()` from `app/clock.py`.
- Tests call `set_fake_today()` to fix the date without patching `datetime.date.today` globally.
- The demo's `/demo/advance-day` calls `advance_fake_day()` and passes the resulting date directly to the scheduler as `as_of`. The scheduler never calls `today()` itself — this eliminates the off-by-one where the clock ticks between "advance" and "schedule".

---

## Entry 7 — Past start-date validation at the API layer

**Facts to record:**
- A SIP start date in the past is rejected with a 400 at `POST /sips`.
- An alternative was to validate only in the chat layer. This was rejected because it is bypassable by anyone hitting the API directly (curl, a second frontend, automated tests).
- The chat layer still provides a friendlier message on top of the 400.

---

## Entry 8 — Named Docker volume for data persistence

**Facts to record:**
- The SQLite database and event log are stored in `/data` inside the container, which is mounted as a named volume (`goldbot_data`).
- This means data survives `docker compose down` and `docker compose up` without bind-mounting a host directory.
- To wipe all data: `docker compose down -v`.
- The DB_PATH and LOG_PATH environment variables point to `/data/gold.db` and `/data/events.jsonl` respectively.
