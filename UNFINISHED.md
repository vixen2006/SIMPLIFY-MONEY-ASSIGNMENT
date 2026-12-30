# Unfinished / Known Limitations

Honest list of what is not done or not production-ready.

---

## Functional gaps

**No real gold price feed.**
The price is a constant from `config.py` (₹12,646.59/g). A production system
would fetch the live price from a provider API, cache it with a TTL, and refuse
new quotes if the feed is stale. The `PRICE_SOURCE_DOWN` env var simulates
failure but there is no actual network call.

**No authentication.**
`user_id` is a plain string passed by the client. Any caller can claim any
`user_id`. A real system would require a login and derive `user_id` from a
verified JWT or session token.

**No SIP resume.**
Once a SIP is cancelled it cannot be reactivated. The lifecycle is
`active → paused → cancelled` (terminal). Resume was noted as out of scope.

**No quote expiry.**
Quotes do not expire. A quote created days ago can still be confirmed. A real
system would add a `expires_at` column and reject stale quotes.

**SIP instalments are not in the purchase ledger.**
SIP instalments go into `sip_instalments`, not `purchases`. The ledger only
shows one-time purchases. A production system would unify these so a user sees
their full gold holding in one place.

**No email / notification.**
There is no way to notify a user that a SIP instalment ran, was skipped, or is
pending.

---

## Infrastructure gaps

**Single SQLite file.**
SQLite works fine for a demo but does not support multiple writers. A
production deployment would use PostgreSQL.

**No database migrations.**
Schema changes require dropping and recreating the database file in development.
There is no Alembic or similar migration tool.

**No secrets management.**
The `.env` file holds the API key. A production system would use a secrets
manager (AWS Secrets Manager, HashiCorp Vault, etc.).

**No rate limiting.**
The API has no rate limiting. A public deployment would need this to prevent
abuse.

---

## Chat / LLM gaps

**Groq only.**
The LLM layer is wired to Groq's `llama-3.1-8b-instant`. Gemini was listed as
an alternative in the spec but is not implemented.

**Chat memory is bounded and not exposed to the UI.**
The bot remembers the last 5 exchanges and a single pending action (buy or SIP)
per user in SQLite. Older messages are dropped from the LLM context, there is
no chat-history API/endpoint, and a new intent overwrites the single pending
slot (e.g. starting a SIP drops an unfinished buy quote).

**Rule-based fallback is English/Hinglish only.**
The rules use English and a small set of Hinglish keywords. Other Indian
languages are not covered.

**Explicit full SIP request still creates immediately.**
If a single message states amount, frequency and an explicit start date
(e.g. "monthly SIP of 500 starting 2024-01-15"), the chat creates the SIP
right away to keep the existing behaviour and tests. SIPs assembled or edited
across turns show a confirmation summary and wait for "yes". A per-message
confirmation flag would make this uniform.

---

## Testing gaps

**No load or concurrency tests.**
The concurrent double-confirm test uses `asyncio.gather` within a single
process. True concurrent requests from separate processes are not tested.

**No Docker integration test.**
The verify script runs against a local server. It is not run inside the Docker
container as part of CI.

**LLM path is not tested.**
All tests force the rules fallback by unsetting `GROQ_API_KEY`. The Groq API
call and JSON parsing are not covered by automated tests.
