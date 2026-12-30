"""
Quote and purchase business logic.

All database writes happen here; routes in main.py only call these functions.

Idempotency
-----------
Two keys protect against double-charges:

1. quote_key  — client UUID sent with POST /quotes.
   If the same key arrives again, we return the existing quote row unchanged.
   This covers: user double-tapping the "Get Quote" button, network retries.

2. purchase_key — client UUID sent with POST /purchases.
   If the same key arrives again, we return the existing purchase row.
   This covers: network retries after a successful purchase.

3. quote.confirmed_at — set atomically when a purchase row is inserted.
   If a quote is already confirmed and a *different* purchase_key arrives,
   we reject the request. This covers: two browser tabs confirming the same
   quote at the same time (only one INSERT succeeds because confirmed_at is
   set inside the same transaction).

Per-user isolation
------------------
Every query filters on user_id. A user can only see and act on their own
quotes and purchases.

Event log
---------
Every significant action is written to events.jsonl via app.events.record.
Keys are never logged. See app/events.py for the full list of event types.
"""

import logging
from decimal import Decimal

import aiosqlite

from app.db import get_db
from app.events import record
from app.models import (
    LedgerEntry,
    LedgerResponse,
    PurchaseResponse,
    QuoteResponse,
)
from app.money import GoldCalculationError, calculate_quote, parse_amount
from app.prices import get_price

logger = logging.getLogger("goldbot.purchases")


# ---------------------------------------------------------------------------
# Quote
# ---------------------------------------------------------------------------

async def create_quote(
    user_id: str,
    amount_raw: str,
    quote_key: str,
) -> QuoteResponse:
    """
    Parse and validate amount, calculate the quote, persist it, and return it.
    If the same quote_key was already used by this user, return the existing row.
    """
    # Validate and parse amount first (raises GoldCalculationError on bad input)
    try:
        amount = parse_amount(amount_raw)
        quote = calculate_quote(amount, get_price())
    except GoldCalculationError as exc:
        record(user_id, "quote.rejected", {
            "amount_raw": amount_raw,
            "reason": str(exc),
        })
        raise

    async with get_db() as conn:
        await conn.execute('BEGIN IMMEDIATE')
        # --- idempotency: return existing quote if key already used ---
        existing = await conn.execute_fetchall(
            "SELECT * FROM quotes WHERE quote_key = ? AND user_id = ?",
            (quote_key, user_id),
        )
        if existing:
            row = existing[0]
            record(user_id, "quote.duplicate", {"quote_id": row["id"]})
            return _quote_row_to_response(row, already_existed=True)

        # --- insert new quote ---
        cursor = await conn.execute(
            """
            INSERT INTO quotes
                (quote_key, user_id, amount_inr, gold_value_inr, gst_inr,
                 grams, price_per_gram)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                quote_key,
                user_id,
                str(quote.amount_inr),
                str(quote.gold_value_inr),
                str(quote.gst_inr),
                str(quote.grams),
                str(quote.price_per_gram),
            ),
        )
        await conn.commit()
        quote_id = cursor.lastrowid

    record(user_id, "quote.created", {
        "quote_id": quote_id,
        "amount": str(quote.amount_inr),
        "grams": str(quote.grams),
        "price_per_gram": str(quote.price_per_gram),
    })
    return QuoteResponse(
        quote_id=quote_id,
        quote_key=quote_key,
        user_id=user_id,
        amount_inr=str(quote.amount_inr),
        gold_value_inr=str(quote.gold_value_inr),
        gst_inr=str(quote.gst_inr),
        grams=str(quote.grams),
        price_per_gram=str(quote.price_per_gram),
    )


# ---------------------------------------------------------------------------
# Purchase
# ---------------------------------------------------------------------------

async def confirm_purchase(
    user_id: str,
    quote_id: int,
    purchase_key: str,
) -> PurchaseResponse:
    """
    Confirm a quote and record the purchase.

    Rules enforced:
    - Quote must exist and belong to this user.
    - Quote must not already be confirmed (no double-charge).
    - If purchase_key already exists for this user, return the existing row
      (network retry safety).
    Both checks happen inside a single transaction so two simultaneous
    requests cannot both succeed.
    """
    async with get_db() as conn:
        await conn.execute('BEGIN IMMEDIATE')
        # --- idempotency: return existing purchase if key already used ---
        existing = await conn.execute_fetchall(
            "SELECT * FROM purchases WHERE purchase_key = ? AND user_id = ?",
            (purchase_key, user_id),
        )
        if existing:
            row = existing[0]
            record(user_id, "purchase.duplicate", {"purchase_id": row["id"]})
            return _purchase_row_to_response(row, already_existed=True)

        # --- fetch the quote (must belong to this user) ---
        rows = await conn.execute_fetchall(
            "SELECT * FROM quotes WHERE id = ? AND user_id = ?",
            (quote_id, user_id),
        )
        if not rows:
            reason = f"Quote {quote_id} not found for this user."
            record(user_id, "purchase.rejected", {
                "quote_id": quote_id,
                "reason": reason,
            })
            raise GoldCalculationError(reason)
        quote_row = rows[0]

        # --- guard against double-charge: quote must not be confirmed yet ---
        if quote_row["confirmed_at"] is not None:
            reason = f"Quote {quote_id} has already been used for a purchase."
            record(user_id, "purchase.rejected", {
                "quote_id": quote_id,
                "reason": reason,
            })
            raise GoldCalculationError(reason)

        # --- mark quote confirmed and insert purchase atomically ---
        await conn.execute(
            "UPDATE quotes SET confirmed_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = ?",
            (quote_id,),
        )
        cursor = await conn.execute(
            """
            INSERT INTO purchases
                (purchase_key, user_id, quote_id, amount_inr, gold_value_inr,
                 gst_inr, grams, price_per_gram)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                purchase_key,
                user_id,
                quote_id,
                quote_row["amount_inr"],
                quote_row["gold_value_inr"],
                quote_row["gst_inr"],
                quote_row["grams"],
                quote_row["price_per_gram"],
            ),
        )
        await conn.commit()
        purchase_id = cursor.lastrowid

    record(user_id, "purchase.confirmed", {
        "purchase_id": purchase_id,
        "quote_id": quote_id,
        "amount": quote_row["amount_inr"],
        "grams": quote_row["grams"],
    })

    # Fetch the full row to get the DB-generated purchased_at timestamp
    async with get_db() as conn:
        rows = await conn.execute_fetchall(
            "SELECT * FROM purchases WHERE id = ?", (purchase_id,)
        )
    return _purchase_row_to_response(rows[0])


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------

async def get_ledger(user_id: str) -> LedgerResponse:
    """
    Return all completed gold acquisitions for a user, ordered oldest first,
    with running totals. Both one-time purchases and completed SIP
    instalments are included; SIP entries are marked kind='sip'.
    """
    async with get_db() as conn:
        purchase_rows = await conn.execute_fetchall(
            """
            SELECT * FROM purchases
            WHERE user_id = ?
            ORDER BY purchased_at ASC
            """,
            (user_id,),
        )
        sip_rows = await conn.execute_fetchall(
            """
            SELECT * FROM sip_instalments
            WHERE user_id = ? AND status = 'completed'
            ORDER BY due_date ASC
            """,
            (user_id,),
        )

    entries: list[LedgerEntry] = [
        LedgerEntry(
            kind="purchase",
            purchase_id=row["id"],
            amount_inr=row["amount_inr"],
            gold_value_inr=row["gold_value_inr"],
            gst_inr=row["gst_inr"],
            grams=row["grams"],
            price_per_gram=row["price_per_gram"],
            purchased_at=row["purchased_at"],
        )
        for row in purchase_rows
    ]
    for row in sip_rows:
        # Recompute the GST split from the stored amount and price so the
        # ledger has the same gold_value/GST fields as one-time purchases.
        sip_quote = calculate_quote(
            Decimal(row["amount_inr"]), Decimal(row["price_per_gram"])
        )
        entries.append(
            LedgerEntry(
                kind="sip",
                sip_id=row["sip_id"],
                instalment_id=row["id"],
                due_date=row["due_date"],
                amount_inr=row["amount_inr"],
                gold_value_inr=str(sip_quote.gold_value_inr),
                gst_inr=str(sip_quote.gst_inr),
                grams=row["grams"],
                price_per_gram=row["price_per_gram"],
                purchased_at=row["executed_at"] or row["due_date"],
            )
        )

    entries.sort(key=lambda e: e.purchased_at or "")

    total_grams = sum(
        (Decimal(e.grams) for e in entries), Decimal("0")
    )
    total_amount = sum(
        (Decimal(e.amount_inr) for e in entries), Decimal("0")
    )

    record(user_id, "ledger.fetched", {"entry_count": len(entries)})
    return LedgerResponse(
        user_id=user_id,
        entries=entries,
        total_grams=str(total_grams),
        total_amount_inr=str(total_amount),
    )


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _quote_row_to_response(row: aiosqlite.Row, already_existed: bool = False) -> QuoteResponse:
    return QuoteResponse(
        quote_id=row["id"],
        quote_key=row["quote_key"],
        user_id=row["user_id"],
        amount_inr=row["amount_inr"],
        gold_value_inr=row["gold_value_inr"],
        gst_inr=row["gst_inr"],
        grams=row["grams"],
        price_per_gram=row["price_per_gram"],
        already_existed=already_existed,
    )


def _purchase_row_to_response(row: aiosqlite.Row, already_existed: bool = False) -> PurchaseResponse:
    return PurchaseResponse(
        purchase_id=row["id"],
        purchase_key=row["purchase_key"],
        user_id=row["user_id"],
        quote_id=row["quote_id"],
        amount_inr=row["amount_inr"],
        gold_value_inr=row["gold_value_inr"],
        gst_inr=row["gst_inr"],
        grams=row["grams"],
        price_per_gram=row["price_per_gram"],
        purchased_at=row["purchased_at"],
        already_existed=already_existed,
    )
