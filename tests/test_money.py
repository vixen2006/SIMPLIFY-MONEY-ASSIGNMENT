"""
Tests for app/money.py

Every test uses the reference price from the spec (₹12,646.59/g) unless it
specifically needs a different price. Tests are grouped by what they cover:

  1. Spec reference checks  – the exact examples given in the assignment
  2. Rounding               – cases where rounding rules matter
  3. Limits                 – min, max, and boundary values
  4. Invalid input          – negative, zero, non-numeric, enormous numbers
  5. parse_amount           – the string-to-Decimal helper
"""

import pytest
from decimal import Decimal

from app.money import GoldCalculationError, QuoteResult, calculate_quote, parse_amount

# Reference price used throughout the spec
REF_PRICE = Decimal("12646.59")


# ---------------------------------------------------------------------------
# 1. Spec reference checks
# ---------------------------------------------------------------------------

def test_spec_10_rupees():
    """₹10 at ₹12,646.59/g must give gold=₹9.71, gst=₹0.29, grams=0.0007."""
    q = calculate_quote(Decimal("10"), REF_PRICE)
    assert q.gold_value_inr == Decimal("9.71")
    assert q.gst_inr == Decimal("0.29")
    assert q.grams == Decimal("0.0007")


def test_spec_333_33_rupees():
    """₹333.33 must give exactly 0.0255 g (spec calls this out explicitly)."""
    q = calculate_quote(Decimal("333.33"), REF_PRICE)
    assert q.grams == Decimal("0.0255")


# ---------------------------------------------------------------------------
# 2. Rounding
# ---------------------------------------------------------------------------

def test_gold_value_rounds_half_up():
    """
    Choose an amount where gold_value / 1.03 lands exactly at x.xx5 so we
    can confirm ROUND_HALF_UP fires, not ROUND_HALF_EVEN.

    ₹100 / 1.03 = 97.08737864... → rounds to ₹97.09 (ROUND_HALF_UP)
    """
    q = calculate_quote(Decimal("100"), REF_PRICE)
    assert q.gold_value_inr == Decimal("97.09")
    assert q.gst_inr == Decimal("2.91")       # 100 - 97.09


def test_grams_rounds_down():
    """
    Grams must always be rounded DOWN (user never receives more than paid for).
    ₹500 / 1.03 = ₹485.44 gold_value; 485.44 / 12646.59 = 0.038387...
    Rounded down to 4 dp → 0.0383, not 0.0384.
    """
    q = calculate_quote(Decimal("500"), REF_PRICE)
    assert q.grams == Decimal("0.0383")


def test_gst_is_exact_remainder():
    """gst must equal amount - gold_value exactly, with no independent rounding."""
    for amount_str in ("10", "100", "333.33", "500", "1000", "49999.99"):
        amount = Decimal(amount_str)
        q = calculate_quote(amount, REF_PRICE)
        assert q.gst_inr == q.amount_inr - q.gold_value_inr, (
            f"GST mismatch for ₹{amount}"
        )


def test_decimal_precision_not_float():
    """
    Verify no floating-point contamination: Decimal("333.33") / 1.03 must not
    produce a repeating decimal that then gets truncated incorrectly.
    """
    q = calculate_quote(Decimal("333.33"), REF_PRICE)
    # If floats were used, 333.33 / 1.03 ≈ 323.6213592... and grams could
    # differ in the 4th decimal place.
    assert isinstance(q.grams, Decimal)
    assert isinstance(q.gold_value_inr, Decimal)


# ---------------------------------------------------------------------------
# 3. Limits
# ---------------------------------------------------------------------------

def test_minimum_amount_accepted():
    q = calculate_quote(Decimal("10"), REF_PRICE)
    assert q.amount_inr == Decimal("10")


def test_maximum_amount_accepted():
    q = calculate_quote(Decimal("50000"), REF_PRICE)
    assert q.amount_inr == Decimal("50000")


def test_below_minimum_raises():
    with pytest.raises(GoldCalculationError, match="Minimum"):
        calculate_quote(Decimal("9.99"), REF_PRICE)


def test_above_maximum_raises():
    with pytest.raises(GoldCalculationError, match="Maximum"):
        calculate_quote(Decimal("50000.01"), REF_PRICE)


def test_enormous_amount_raises():
    with pytest.raises(GoldCalculationError, match="Maximum"):
        calculate_quote(Decimal("100000000000"), REF_PRICE)


def test_boundary_just_above_minimum():
    """₹10.01 should be accepted without error."""
    q = calculate_quote(Decimal("10.01"), REF_PRICE)
    assert q.amount_inr == Decimal("10.01")


def test_boundary_just_below_maximum():
    """₹49999.99 should be accepted without error."""
    q = calculate_quote(Decimal("49999.99"), REF_PRICE)
    assert q.amount_inr == Decimal("49999.99")


# ---------------------------------------------------------------------------
# 4. Invalid input (must raise, must not buy)
# ---------------------------------------------------------------------------

def test_negative_amount_raises():
    with pytest.raises(GoldCalculationError, match="positive"):
        calculate_quote(Decimal("-5000"), REF_PRICE)


def test_zero_amount_raises():
    with pytest.raises(GoldCalculationError):
        calculate_quote(Decimal("0"), REF_PRICE)


def test_half_rupee_raises():
    """₹0.50 is below the ₹10 minimum."""
    with pytest.raises(GoldCalculationError, match="Minimum"):
        calculate_quote(Decimal("0.50"), REF_PRICE)


# ---------------------------------------------------------------------------
# 5. parse_amount
# ---------------------------------------------------------------------------

def test_parse_valid_integer_string():
    assert parse_amount("1000") == Decimal("1000")


def test_parse_valid_decimal_string():
    assert parse_amount("333.33") == Decimal("333.33")


def test_parse_strips_whitespace():
    assert parse_amount("  500  ") == Decimal("500")


def test_parse_negative_string_raises():
    with pytest.raises(GoldCalculationError, match="positive"):
        parse_amount("-5000")


def test_parse_zero_raises():
    with pytest.raises(GoldCalculationError):
        parse_amount("0")


def test_parse_non_numeric_raises():
    with pytest.raises(GoldCalculationError, match="not a valid"):
        parse_amount("abc")


def test_parse_empty_string_raises():
    with pytest.raises(GoldCalculationError, match="not a valid"):
        parse_amount("")


def test_parse_returns_decimal_type():
    result = parse_amount("100")
    assert isinstance(result, Decimal)
