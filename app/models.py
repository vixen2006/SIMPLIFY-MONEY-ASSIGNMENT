"""
Pydantic models for API request and response bodies.

All monetary values are carried as strings in the API so that JSON serialisation
never converts them to floats. The frontend displays them directly; the backend
always converts back to Decimal before any arithmetic.
"""

from typing import Optional
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

class QuoteRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    amount_inr: str = Field(..., description="Rupee amount as a string, e.g. '500.00'")
    # Client supplies a UUID so that a retried request returns the same quote
    # instead of creating a duplicate. Required — the UI generates one per click.
    quote_key: str = Field(..., min_length=1, max_length=64)


class PurchaseRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    quote_id: int = Field(..., description="ID returned by POST /quotes")
    # Client supplies a key so a double-tap or network retry cannot double-charge.
    purchase_key: str = Field(..., min_length=1, max_length=64)


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------

class QuoteResponse(BaseModel):
    quote_id: int
    quote_key: str
    user_id: str
    amount_inr: str
    gold_value_inr: str
    gst_inr: str
    grams: str
    price_per_gram: str
    already_existed: bool = False   # True when the same quote_key was reused


class PurchaseResponse(BaseModel):
    purchase_id: int
    purchase_key: str
    user_id: str
    quote_id: int
    amount_inr: str
    gold_value_inr: str
    gst_inr: str
    grams: str
    price_per_gram: str
    purchased_at: str
    already_existed: bool = False   # True when the same purchase_key was reused


class LedgerEntry(BaseModel):
    purchase_id: int
    amount_inr: str
    gold_value_inr: str
    gst_inr: str
    grams: str
    price_per_gram: str
    purchased_at: str


class LedgerResponse(BaseModel):
    user_id: str
    entries: list[LedgerEntry]
    total_grams: str
    total_amount_inr: str


class ErrorResponse(BaseModel):
    detail: str
