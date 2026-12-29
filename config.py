"""
Central configuration.

Gold price and purchase limits are defined here.
The price can be overridden by setting GOLD_PRICE_PER_GRAM in .env,
which is useful for local testing. The app still runs with no .env at all.
"""

import os
from decimal import Decimal

from dotenv import load_dotenv

load_dotenv()

# Rupees per gram. This is the reference price used throughout the assignment.
# Source: config file (overridable via env for tests).
_env_price = os.getenv("GOLD_PRICE_PER_GRAM", "").strip()
GOLD_PRICE_PER_GRAM: Decimal = Decimal(_env_price) if _env_price else Decimal("12646.59")

# GST rate on gold purchases (3 %)
GST_RATE: Decimal = Decimal("0.03")

# Purchase limits in rupees (inclusive)
MIN_PURCHASE_INR: Decimal = Decimal("10")
MAX_PURCHASE_INR: Decimal = Decimal("50000")
