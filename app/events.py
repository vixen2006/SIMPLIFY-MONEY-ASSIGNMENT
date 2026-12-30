"""
Durable per-user event log.

Every significant action is appended as a JSON object on its own line to
events.jsonl (newline-delimited JSON, easy to grep and parse).

Format of each line
-------------------
{
  "ts":      "2024-01-15T10:23:45.123Z",   // UTC ISO-8601
  "user_id": "alice",
  "event":   "quote.created",              // see EVENT TYPES below
  "data":    { ... }                        // event-specific fields
}

EVENT TYPES
-----------
quote.created       amount, grams, quote_id, price_per_gram
quote.duplicate     quote_id (same quote_key reused — not an error)
quote.rejected      amount_raw, reason (validation failure)
purchase.confirmed  purchase_id, quote_id, amount, grams
purchase.duplicate  purchase_id (same purchase_key reused — not an error)
purchase.rejected   quote_id, reason (already confirmed, wrong user, etc.)
ledger.fetched      entry_count
sip.created         sip_id, amount, frequency, start_date
sip.duplicate       sip_id (same sip_key or identical active SIP)
sip.rejected        amount_raw, reason
sip.paused          sip_id
sip.cancelled       sip_id
sip.instalment.completed  sip_id, due_date, amount, grams
sip.instalment.pending    sip_id, due_date, reason
sip.instalment.skipped    sip_id, due_date, note

SAFETY
------
- Keys (quote_key, purchase_key) are NEVER written to the log.
- user_id IS written — it is needed to reconstruct a journey.
- The log file path is controlled by the LOG_PATH env var (default events.jsonl).
- Writes are synchronous (append + flush) so a crash cannot corrupt earlier lines.
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

_LOG_PATH = os.getenv("LOG_PATH", "events.jsonl")
_std_logger = logging.getLogger("goldbot.events")


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def record(user_id: str, event: str, data: dict[str, Any]) -> None:
    """
    Append one event to the log file.

    Never raises: if the write fails (e.g. disk full) we log the error to
    the standard logger and continue — a logging failure must not break a
    purchase.
    """
    entry = {
        "ts": _now_utc(),
        "user_id": user_id,
        "event": event,
        "data": data,
    }
    line = json.dumps(entry, ensure_ascii=False)
    try:
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
    except OSError as exc:
        _std_logger.error("events: failed to write log entry: %s", exc)
