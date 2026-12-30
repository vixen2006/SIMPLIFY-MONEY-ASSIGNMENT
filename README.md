# Gold Bot — Simplify Money / Kuber.AI Assignment

A chatbot that answers gold questions, handles simulated digital gold purchases, and manages Gold SIPs (Systematic Investment Plans), plus a static Penny UI. Built with FastAPI, SQLite, and an optional Groq LLM key (falls back to rule-based intent detection without one).

---

## Running in under 5 minutes

### Option A — Docker (recommended, no Python setup needed)

```bash
# 1. Clone and enter the project
git clone https://github.com/vixen2006/SIMPLIFY-MONEY-ASSIGNMENT.git
cd SIMPLIFY-MONEY-ASSIGNMENT/gold-bot

# 2. (Optional) add your Groq API key for LLM-powered chat
cp .env.example .env
# edit .env and set GROQ_API_KEY=your_key_here

# 3. Start
docker compose up --build

# 4. Open http://localhost:8000
```

That's it. The database and event log persist in a Docker named volume (`goldbot_data`) across restarts.

### Option B — Local Python

Requires Python 3.11+.

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS / Linux

# 2. Install dependencies
pip install -r requirements.txt

# 3. (Optional) add your Groq API key
cp .env.example .env
# edit .env and set GROQ_API_KEY=your_key_here

# 4. Start the server
uvicorn app.main:app --reload

# 5. Open http://localhost:8000
```

---

## Running the tests

```bash
pytest -q
```

257 tests across money calculations, purchases, SIPs, event log, chat intent routing, help/explain intents, and the Penny UI API.

---

## Running the verify script

With the server running (either locally or via Docker):

```bash
python verify.py
```

This exercises the full sequence: quote → purchase → duplicate-purchase check → SIP creation → 3 day advances → pause → cancel → bad amounts → chat round-trip → unsafe message check. Prints a pass/fail summary and then prints the test user's full event journey from the log.

---

## Printing one user's event journey

```bash
python show_journey.py alice
# or, if running via Docker and the log is on the volume:
python show_journey.py alice /data/events.jsonl
```

---

## Simulating a price source failure

```bash
PRICE_SOURCE_DOWN=1 uvicorn app.main:app --reload
# Windows PowerShell:
$env:PRICE_SOURCE_DOWN="1"; .venv\Scripts\python -m uvicorn app.main:app --reload
```

When `PRICE_SOURCE_DOWN=1`, SIP instalments that fall due are held as `pending` instead of executing. The next time the scheduler runs (via "Advance one day"), the pending instalment is skipped and the new due date is attempted.

---

## The Penny UI

The app serves a static single-page UI at `/` (files: `app/static/index.html`, `app/static/style.css`, `app/static/app.js`). It provides the film/Skip/Replay intro, the How-it-works board, chat, buy, SIPs, ledger, and demo controls (advance day, price-source switch). Chat bubbles no longer show the backend `intent`/`source` labels; those stay in the API response and in the event log. Read-only helpers exist for the UI: `GET /chat/history` (per-user messages and pending action) and `GET /price` (current 24K (99.9%) price per gram).

---

## Help and explain intents

Penny recognizes:

- `help` — "what can you do", "help", "kya kya kar sakte ho", and typos/Hinglish variants.
- `explain` with a topic: `sip`, `digital_gold`, `24k`, `gst`, `grams`, `quotes`, `pause`, `cancel`, `pause_cancel`, or `sell`.

Replies are written in code and match what the app really does; selling, 22K/18K, physical gold delivery, and resume are explicitly called out as not supported. A question never creates a quote, SIP, purchase, or pending action, and never erases one; only truly unclear input gets a single clarifying question.

---

## Project layout

```
gold-bot/
├── app/
│   ├── clock.py        single source of "today"; overridable in tests
│   ├── chat.py         chat dispatcher using per-user memory + pending action
│   ├── db.py           SQLite schema and connection helper
│   ├── events.py       durable per-user event log (JSON lines)
│   ├── intent.py       intent detection: Groq/Gemini LLM + rule-based fallback
│   ├── main.py         FastAPI routes and the static Penny UI
│   ├── memory.py       per-user chat history and pending action (SQLite)
│   ├── models.py       Pydantic request / response shapes
│   ├── money.py        gold price calculations (Decimal only, no floats)
│   ├── prices.py       runtime price source (env/demo switch, PriceSourceError)
│   ├── purchases.py    quote and purchase logic with idempotency
│   ├── sips.py         SIP lifecycle, scheduler, missed-instalment policy
│   └── static/         served UI: index.html, style.css, app.js
├── tests/
│   ├── test_money.py
│   ├── test_purchases.py
│   ├── test_events.py
│   ├── test_sips.py
│   ├── test_chat.py
│   ├── test_chat_memory.py
│   ├── test_help_explain.py
│   └── test_ui_api.py
├── config.py           gold price and purchase limits (env-overridable)
├── show_journey.py     CLI: print one user's event log in order
├── verify.py           end-to-end verify script
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
├── DECISIONS.md
├── AI_DISCLOSURE.md
└── UNFINISHED.md
```

---

## Key design choices

**All money as Decimal, never float.** Every rupee and gram value is computed and stored as a string representation of a Python `Decimal`. JSON serialisation never touches a float, so no precision is lost between the calculation and the database.

**Idempotency keys on every write.** `quote_key`, `purchase_key`, and `sip_key` are client-supplied UUIDs. Sending the same key twice returns the existing row unchanged — no double charges, even under network retries or concurrent requests.

**Chat memory with newest-message priority.** Each user's last 5 exchanges and one pending action (buy or SIP) live in SQLite, keyed by `user_id`. The newest message always wins: changing the amount creates a new quote and abandons the old one, topic changes are answered directly, errors keep the pending action so "try again" works, and "cancel"/"no"/"rehne do" clears it. The server's pending quote is authoritative; a client-supplied `quote_id` cannot confirm a stale quote. Nothing is bought or set up without the latest details being confirmed, and all prices/amounts come from code. See `DECISIONS.md` Entry 4.

**Questions never act.** Help, explain, gold_info, investment_advice, itr_query, smalltalk, unrelated, and unclear are read-only: they never create a quote, SIP, or purchase, and never erase or overwrite a pending action. Only imperatives/confirmations can act, and questions still keep the pending action usable.

**Single clock module.** `app/clock.py` is the only place that reads the current date. Tests override it with `set_fake_today()`; the demo's "Advance one day" button calls `advance_fake_day()`. This eliminates the class of off-by-one bugs where the validator and the scheduler disagree on what day it is.

**LLM as a classifier only.** The LLM returns an intent and extracted fields. All validation (amount limits, date checks, ownership) is done in Python. The LLM result is treated as untrusted input — a local unsafe-pattern check runs before and after the LLM call.

**Missed-instalment policy.** On resume after downtime, only the most recent missed instalment per SIP runs at the current price. Older missed dates are logged as `skipped` with no charge. See `DECISIONS.md` for the full reasoning.
