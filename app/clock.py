"""
Application clock — single source of truth for "today".

Every piece of code that needs the current date calls today() from here.
This covers:
  - SIP start-date validation (must not be in the past)
  - Scheduler deciding which instalments are due
  - Demo /demo/advance-day endpoint

Tests override _fake_today to fix the date without touching real time.

All dates are plain date objects (no time, no timezone).  The scheduler
compares dates, not datetimes, so there is no UTC/local ambiguity.
"""

import datetime
from typing import Optional

# When set, today() returns this value instead of the real date.
# Tests set this via set_fake_today(); production code never touches it.
_fake_today: Optional[datetime.date] = None


def today() -> datetime.date:
    if _fake_today is not None:
        return _fake_today
    return datetime.date.today()


def set_fake_today(d: Optional[datetime.date]) -> None:
    """Set a fixed date for tests. Pass None to restore real-time behaviour."""
    global _fake_today
    _fake_today = d


def advance_fake_day() -> datetime.date:
    """
    Move the fake clock forward by one day and return the new date.
    Raises RuntimeError if no fake date is set (protects production).
    """
    global _fake_today
    if _fake_today is None:
        raise RuntimeError("advance_fake_day called but no fake date is set.")
    _fake_today += datetime.timedelta(days=1)
    return _fake_today
