"""
Gold price source with a runtime failure switch for the demo.

`PRICE_SOURCE_DOWN=1` (env var) or `set_price_down(True)` (demo endpoint)
makes every price lookup fail with PriceSourceError. The switch is checked
on each call, so the demo page can toggle it without restarting the server.
"""

import os
from decimal import Decimal

from config import GOLD_PRICE_PER_GRAM


class PriceSourceError(Exception):
    """Raised when the price source is unavailable."""


def is_price_down() -> bool:
    return os.getenv("PRICE_SOURCE_DOWN", "0") == "1"


def set_price_down(down: bool) -> None:
    """Toggle the runtime price-failure switch (takes effect immediately)."""
    os.environ["PRICE_SOURCE_DOWN"] = "1" if down else "0"


def get_price() -> Decimal:
    """Return the current gold price, or raise PriceSourceError if down."""
    if is_price_down():
        raise PriceSourceError("Gold price source is currently unavailable.")
    return GOLD_PRICE_PER_GRAM
