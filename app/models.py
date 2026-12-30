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
    kind: str = "purchase"          # "purchase" | "sip"
    purchase_id: Optional[int] = None
    sip_id: Optional[int] = None
    instalment_id: Optional[int] = None
    due_date: Optional[str] = None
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


# ---------------------------------------------------------------------------
# SIP models
# ---------------------------------------------------------------------------

class SipCreateRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    amount_inr: str = Field(..., description="Instalment amount as a string, e.g. '500'")
    frequency: str = Field(..., description="daily | weekly | monthly")
    start_date: str = Field(..., description="First due date, YYYY-MM-DD")
    sip_key: str = Field(..., min_length=1, max_length=64, description="Client idempotency key")


class SipResponse(BaseModel):
    sip_id: int
    sip_key: str
    user_id: str
    amount_inr: str
    frequency: str
    start_date: str
    next_due: str
    status: str
    created_at: str
    already_existed: bool = False


class InstalmentResponse(BaseModel):
    instalment_id: int
    sip_id: int
    user_id: str
    due_date: str
    status: str           # completed | skipped | pending
    amount_inr: Optional[str] = None
    grams: Optional[str] = None
    price_per_gram: Optional[str] = None
    note: Optional[str] = None
    executed_at: Optional[str] = None


class AdvanceDayResponse(BaseModel):
    new_date: str
    instalments_run: list[InstalmentResponse]


# ---------------------------------------------------------------------------
# Chat models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    message: str = Field(..., min_length=1, max_length=2000)
    quote_id: Optional[int] = None   # present when user is confirming a quote
    sip_id:   Optional[int] = None   # present when user is confirming a SIP action
    is_first_message: Optional[bool] = None  # True on first turn of a session


class ChatResponse(BaseModel):
    reply: str
    action: str             # none | show_quote | purchase_done | show_sip_form |
                            #        sip_done | show_sip_list
    quote:    Optional[dict] = None
    purchase: Optional[dict] = None
    sip:      Optional[dict] = None
    intent:   str = ""      # for debugging / AI disclosure
    source:   str = ""      # "llm" or "rules"
