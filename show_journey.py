"""
Print one user's full event journey from events.jsonl, in time order.

Usage
-----
    python show_journey.py <user_id> [path/to/events.jsonl]

If no log path is given it defaults to events.jsonl in the current directory.

Output format (one line per event)
-----------------------------------
2024-01-15T10:23:45.123Z  alice  quote.created       amount=₹500 grams=0.0383
2024-01-15T10:23:51.456Z  alice  purchase.confirmed  purchase_id=1 quote_id=1 ...
"""

import json
import sys
from pathlib import Path


def _format_data(data: dict) -> str:
    return "  ".join(f"{k}={v}" for k, v in data.items())


def show_journey(user_id: str, log_path: str = "events.jsonl") -> None:
    path = Path(log_path)
    if not path.exists():
        print(f"Log file not found: {path}")
        sys.exit(1)

    found = 0
    with path.open(encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                print(f"  [line {lineno}: malformed JSON, skipped]")
                continue

            if entry.get("user_id") != user_id:
                continue

            ts = entry.get("ts", "?")
            event = entry.get("event", "?")
            data = entry.get("data", {})
            print(f"{ts}  {user_id}  {event:<28}  {_format_data(data)}")
            found += 1

    if found == 0:
        print(f"No events found for user '{user_id}' in {path}")
    else:
        print(f"\n--- {found} event(s) for '{user_id}' ---")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python show_journey.py <user_id> [events.jsonl]")
        sys.exit(1)
    uid = sys.argv[1]
    lp = sys.argv[2] if len(sys.argv) > 2 else "events.jsonl"
    show_journey(uid, lp)
