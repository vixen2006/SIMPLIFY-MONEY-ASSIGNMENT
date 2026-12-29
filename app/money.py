"""
Gold purchase calculations.

All arithmetic uses Decimal to avoid floating-point drift.
Rounding rules:
  - gold_value  : ROUND_HALF_UP to 2 decimal places
  - gst         : derived (amount - gold_value), so it also has 2 dp
  - grams       : ROUND_DOWN to 4 decimal places (user never gets more than paid for)

Reference check (from a real ₹10 purchase in the app):
  ₹10 at ₹12,646.59/g  →  gold_value=₹9.71, gst=₹0.29, grams=0.0007
"""

from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import NamedTuple

from config import (
    GST_RATE,
    MAX_PURCHASE_INR,
    MIN_PURCHASE_INR,
)


class QuoteResult(NamedTuple):
    amount_inr: Decimal       # what the user pays (₹)
    gold_value_inr: Decimal   # amount minus GST (₹)
    gst_inr: Decimal          # GST portion (₹)
    grams: Decimal            # gold the user receives (g)
    price_per_gram: Decimal   # gold price used for this quote (₹/g)


class GoldCalculationError(ValueError):
    """Raised when an amount is outside the allowed range or otherwise invalid."""


def calculate_quote(amount_inr: Decimal, price_per_gram: Decimal) -> QuoteResult:
    """
    Given a rupee amount and a gold price, return a full quote.

    Raises GoldCalculationError if the amount is outside [MIN, MAX].
    """
    # --- validation ---
    if amount_inr <= 0:
        raise GoldCalculationError("Amount must be positive.")
    if amount_inr < MIN_PURCHASE_INR:
        raise GoldCalculationError(
            f"Minimum purchase is ₹{MIN_PURCHASE_INR}. You entered ₹{amount_inr}."
        )
    if amount_inr > MAX_PURCHASE_INR:
        raise GoldCalculationError(
            f"Maximum purchase is ₹{MAX_PURCHASE_INR}. You entered ₹{amount_inr}."
        )

    # --- arithmetic ---
    # GST is already included in amount_inr:
    #   amount = gold_value * 1.03  =>  gold_value = amount / 1.03
    gold_value = (amount_inr / (Decimal("1") + GST_RATE)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    gst = amount_inr - gold_value                    # exact, 2 dp
    grams = (gold_value / price_per_gram).quantize(
        Decimal("0.0001"), rounding=ROUND_DOWN
    )

    return QuoteResult(
        amount_inr=amount_inr,
        gold_value_inr=gold_value,
        gst_inr=gst,
        grams=grams,
        price_per_gram=price_per_gram,
    )


def parse_amount(raw: str) -> Decimal:
    """
    Convert a user-supplied string to a Decimal rupee amount.

    Raises GoldCalculationError for anything that isn't a valid positive number.
    This is called before calculate_quote so validation stays in one place.
    """
    try:
        value = Decimal(str(raw).strip())
    except Exception:
        raise GoldCalculationError(f"'{raw}' is not a valid rupee amount.")

    if value <= Decimal("0"):
        raise GoldCalculationError(
            f"Amount must be positive. You entered ₹{value}."
        )
    return value
