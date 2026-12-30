"""
SIP (Systematic Investment Plan) business logic.

Lifecycle
---------
  create  → active
  pause   → paused   (no instalments run while paused)
  cancel  → cancelled (terminal; cannot be resumed)
  resume  is not in scope for this step — a cancelled SIP stays cancelled.

Due-date rules
--------------
  daily   : next_due = previous_due + 1 day
  weekly  : next_due = previous_due + 7 days
  monthly : next_due = same day-of-month next month, clamped to last day of
            that month (e.g. Jan 31 → Feb 28/29, Mar 31).

Missed-instalment policy (decided in DECISIONS.md)
---------------------------------------------------
When the scheduler runs for a SIP whose next_due is in the past:
  - All dates strictly before today that are NOT the most-recent missed date
    are recorded as 'skipped' with no charge.
  - The most-recent missed date is treated as today's instalment and executed
    normally (or held as 'pending' if the price source is down).
  - next_due is then advanced past today.

Price-source-down behaviour
---------------------------
  If PRICE_SOURCE_DOWN env var is "1" (set by the demo), calculate_quote
  raises PriceSourceError. The scheduler records the instalment as 'pending'
  and does NOT advance next_due, so the same date will be retried next time.
  But if a newer due date arrives before the price recovers, the pending
  instalment is marked 'skipped' (missed-instalment policy above) and the
  new date is attempted.

Idempotency
-----------
  sip_key      — prevents duplicate SIP creation.
  (sip_id, due_date) UNIQUE constraint — prevents duplicate instalments even
  if the scheduler is called twice for the same day.

Per-user isolation
------------------
  All queries filter on user_id.
"""

import datetime
import logging
from decimal import Decimal
from typing import Optional

from app.clock import today
from app.db import get_db
from app.events import record
from app.models import InstalmentResponse, SipResponse
from app.money import GoldCalculationError, calculate_quote, parse_amount
from app.prices import PriceSourceError, get_price
from config import GOLD_PRICE_PER_GRAM

logger = logging.getLogger("goldbot.sips")

VALID_FREQUENCIES = {"daily", "weekly", "monthly"}


class SipError(ValueError):
    """Raised for SIP-specific validation and state errors."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _next_monthly(base: datetime.date, anchor_day: Optional[int] = None) -> datetime.date:
    """
    Return the anchor day-of-month in the month following `base`, clamped to
    the last day of that month. The anchor day comes from the SIP's start
    date, so Jan 31 -> Feb 28/29 -> Mar 31 -> Apr 30 (the schedule returns to
    the 31st after a short month).
    """
    day = anchor_day or base.day
    month = base.month + 1
    year = base.year
    if month > 12:
        month = 1
        year += 1
    # clamp to last day of target month
    import calendar
    last_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, min(day, last_day))


def _advance_due(
    current: datetime.date, frequency: str, anchor_day: Optional[int] = None
) -> datetime.date:
    if frequency == "daily":
        return current + datetime.timedelta(days=1)
    elif frequency == "weekly":
        return current + datetime.timedelta(weeks=1)
    elif frequency == "monthly":
        return _next_monthly(current, anchor_day)
    raise SipError(f"Unknown frequency: {frequency}")


def _get_price() -> Decimal:
    """
    Return the current gold price. Raises PriceSourceError when the demo
    price-failure switch is on (PRICE_SOURCE_DOWN=1 or /demo/price-source).
    """
    return get_price()


def _row_to_sip(row, already_existed: bool = False) -> SipResponse:
    return SipResponse(
        sip_id=row["id"],
        sip_key=row["sip_key"],
        user_id=row["user_id"],
        amount_inr=row["amount_inr"],
        frequency=row["frequency"],
        start_date=row["start_date"],
        next_due=row["next_due"],
        status=row["status"],
        created_at=row["created_at"],
        already_existed=already_existed,
    )


def _row_to_instalment(row) -> InstalmentResponse:
    return InstalmentResponse(
        instalment_id=row["id"],
        sip_id=row["sip_id"],
        user_id=row["user_id"],
        due_date=row["due_date"],
        status=row["status"],
        amount_inr=row["amount_inr"],
        grams=row["grams"],
        price_per_gram=row["price_per_gram"],
        note=row["note"],
        executed_at=row["executed_at"],
    )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

async def create_sip(
    user_id: str,
    amount_raw: str,
    frequency: str,
    start_date_str: str,
    sip_key: str,
) -> SipResponse:
    """
    Validate inputs, persist a new SIP, and return it.
    Returns the existing SIP if sip_key was already used (idempotency).
    """
    # --- validate frequency ---
    if frequency not in VALID_FREQUENCIES:
        raise SipError(
            f"frequency must be one of: {', '.join(sorted(VALID_FREQUENCIES))}."
        )

    # --- validate amount ---
    try:
        amount_decimal = parse_amount(amount_raw)   # raises GoldCalculationError on bad input
        calculate_quote(amount_decimal, GOLD_PRICE_PER_GRAM)
    except GoldCalculationError as exc:
        record(user_id, "sip.rejected", {"amount_raw": amount_raw, "reason": str(exc)})
        raise SipError(str(exc))

    # --- validate start date ---
    try:
        start_date = datetime.date.fromisoformat(start_date_str)
    except ValueError:
        raise SipError(
            f"start_date must be in YYYY-MM-DD format. Got: '{start_date_str}'."
        )

    if start_date < today():
        raise SipError(
            f"start_date {start_date_str} is in the past. "
            f"Today is {today().isoformat()}. Please choose today or a future date."
        )

    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")

        # idempotency
        existing = await conn.execute_fetchall(
            "SELECT * FROM sips WHERE sip_key = ? AND user_id = ?",
            (sip_key, user_id),
        )
        if existing:
            record(user_id, "sip.duplicate", {"sip_id": existing[0]["id"]})
            return _row_to_sip(existing[0], already_existed=True)

        # A user creating the exact same active SIP again (same amount,
        # frequency and start date), even with a new key, gets the existing
        # SIP instead of a duplicate schedule.
        active_same = await conn.execute_fetchall(
            """
            SELECT * FROM sips
            WHERE user_id = ? AND status = 'active'
              AND frequency = ? AND start_date = ?
            ORDER BY id ASC
            """,
            (user_id, frequency, start_date_str),
        )
        for row in active_same:
            if Decimal(row["amount_inr"]) == amount_decimal:
                record(user_id, "sip.duplicate", {"sip_id": row["id"]})
                return _row_to_sip(row, already_existed=True)

        cursor = await conn.execute(
            """
            INSERT INTO sips (sip_key, user_id, amount_inr, frequency, start_date, next_due)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sip_key, user_id, str(amount_decimal),
             frequency, start_date_str, start_date_str),
        )
        await conn.commit()
        sip_id = cursor.lastrowid

    rows = await _fetch_sip(sip_id)
    record(user_id, "sip.created", {
        "sip_id": sip_id, "amount": amount_raw,
        "frequency": frequency, "start_date": start_date_str,
    })
    # A SIP starting today runs its first instalment immediately. If the
    # price source is down the instalment is held as pending and next_due
    # stays on today's date so it is retried later.
    if start_date == today():
        await run_due_instalments(sip_id, today())
        rows = await _fetch_sip(sip_id)
    return _row_to_sip(rows)


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------

async def list_sips(user_id: str) -> list[SipResponse]:
    async with get_db() as conn:
        rows = await conn.execute_fetchall(
            "SELECT * FROM sips WHERE user_id = ? ORDER BY created_at ASC",
            (user_id,),
        )
    return [_row_to_sip(r) for r in rows]


# ---------------------------------------------------------------------------
# Pause / Cancel
# ---------------------------------------------------------------------------

async def pause_sip(user_id: str, sip_id: int) -> SipResponse:
    return await _set_status(user_id, sip_id, "paused", allowed_from={"active"})


async def cancel_sip(user_id: str, sip_id: int) -> SipResponse:
    return await _set_status(user_id, sip_id, "cancelled", allowed_from={"active", "paused"})


async def _set_status(
    user_id: str, sip_id: int, new_status: str, allowed_from: set
) -> SipResponse:
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        rows = await conn.execute_fetchall(
            "SELECT * FROM sips WHERE id = ? AND user_id = ?",
            (sip_id, user_id),
        )
        if not rows:
            raise SipError(f"SIP {sip_id} not found for this user.")
        row = rows[0]
        if row["status"] not in allowed_from:
            raise SipError(
                f"Cannot set SIP {sip_id} to '{new_status}' "
                f"from status '{row['status']}'."
            )
        await conn.execute(
            "UPDATE sips SET status = ? WHERE id = ?", (new_status, sip_id)
        )
        await conn.commit()

    record(user_id, f"sip.{new_status}", {"sip_id": sip_id})
    rows = await _fetch_sip(sip_id)
    return _row_to_sip(rows)


# ---------------------------------------------------------------------------
# Scheduler — run due instalments for one SIP
# ---------------------------------------------------------------------------

async def run_due_instalments(sip_id: int, as_of: datetime.date) -> list[InstalmentResponse]:
    """
    Examine one SIP and execute any instalment(s) that are due on or before
    `as_of`. The caller supplies `as_of` so the scheduler and the demo clock
    always agree on the reference date — avoiding the race where `today()`
    is read after the clock has already ticked forward.

    The entire check-charge-advance sequence for one SIP runs inside a single
    BEGIN IMMEDIATE transaction on one connection. Two scheduler runs racing
    on the same due date therefore serialise: the first commits the completed
    instalment and advances next_due, and the second sees that committed state
    and does not charge again. Journey events are written only after commit.
    """
    events: list[tuple[str, str, dict]] = []
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            rows = await conn.execute_fetchall(
                "SELECT * FROM sips WHERE id = ?", (sip_id,)
            )
            if not rows or rows[0]["status"] != "active":
                await conn.rollback()
                return []
            results, events = await _run_due_in_transaction(conn, rows[0], as_of)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    for ev_user_id, ev_name, ev_data in events:
        record(ev_user_id, ev_name, ev_data)
    return results


def _quote_for_sip(sip):
    price = _get_price()
    amount = parse_amount(sip["amount_inr"])
    return calculate_quote(amount, price)


async def _run_due_in_transaction(conn, sip, as_of: datetime.date):
    """All DB work for one SIP's due instalments, inside the caller's tx."""
    sip_id = sip["id"]
    anchor_day = datetime.date.fromisoformat(sip["start_date"]).day
    user_id = sip["user_id"]
    frequency = sip["frequency"]
    results: list[InstalmentResponse] = []
    events: list[tuple[str, str, dict]] = []

    async def set_next_due(due_date: datetime.date) -> None:
        new_due = _advance_due(due_date, frequency, anchor_day)
        await conn.execute(
            "UPDATE sips SET next_due = ? WHERE id = ?",
            (new_due.isoformat(), sip_id),
        )

    # A pending instalment is retried rather than skipped when a later due
    # date arrives. If the price is still down it stays pending.
    pending_rows = await conn.execute_fetchall(
        """
        SELECT * FROM sip_instalments
        WHERE sip_id = ? AND status = 'pending' AND due_date <= ?
        ORDER BY due_date ASC LIMIT 1
        """,
        (sip_id, as_of.isoformat()),
    )
    if pending_rows:
        pending_date = datetime.date.fromisoformat(pending_rows[0]["due_date"])
        try:
            quote = _quote_for_sip(sip)
            inst = await _upsert_instalment_tx(
                conn,
                sip_id=sip_id,
                user_id=user_id,
                due_date=pending_date,
                status="completed",
                amount_inr=str(quote.amount_inr),
                grams=str(quote.grams),
                price_per_gram=str(quote.price_per_gram),
            )
            await set_next_due(pending_date)
            events.append((user_id, "sip.instalment.completed", {
                "sip_id": sip_id,
                "due_date": pending_date.isoformat(),
                "amount": str(quote.amount_inr),
                "grams": str(quote.grams),
            }))
            results.append(inst)
        except PriceSourceError as exc:
            inst = await _upsert_instalment_tx(
                conn,
                sip_id=sip_id,
                user_id=user_id,
                due_date=pending_date,
                status="pending",
                note=str(exc),
            )
            events.append((user_id, "sip.instalment.pending", {
                "sip_id": sip_id,
                "due_date": pending_date.isoformat(),
                "reason": str(exc),
            }))
            results.append(inst)
            return results, events
        except GoldCalculationError as exc:
            inst = await _upsert_instalment_tx(
                conn,
                sip_id=sip_id,
                user_id=user_id,
                due_date=pending_date,
                status="skipped",
                note=f"Calculation error: {exc}",
            )
            await set_next_due(pending_date)
            events.append((user_id, "sip.instalment.skipped", {
                "sip_id": sip_id,
                "due_date": pending_date.isoformat(),
                "note": str(exc),
            }))
            results.append(inst)

        fresh = await conn.execute_fetchall(
            "SELECT * FROM sips WHERE id = ?", (sip_id,)
        )
        if not fresh or fresh[0]["status"] != "active":
            return results, events
        sip = fresh[0]

    current_due = datetime.date.fromisoformat(sip["next_due"])

    # Build the list of all due dates from next_due up to and including as_of
    due_dates: list[datetime.date] = []
    d = current_due
    while d <= as_of:
        due_dates.append(d)
        d = _advance_due(d, frequency, anchor_day)

    if not due_dates:
        return results, events

    # Dates before the most recent one are skipped (missed-instalment policy)
    dates_to_skip = due_dates[:-1]
    date_to_run = due_dates[-1]

    # --- record skipped dates ---
    for skip_date in dates_to_skip:
        inst = await _upsert_instalment_tx(
            conn,
            sip_id=sip_id,
            user_id=user_id,
            due_date=skip_date,
            status="skipped",
            note="Missed while app was offline (skipped per policy)",
        )
        events.append((user_id, "sip.instalment.skipped", {
            "sip_id": sip_id, "due_date": skip_date.isoformat(),
            "note": "offline-missed",
        }))
        results.append(inst)

    # --- attempt the most recent due date ---
    # Check if already completed (scheduler called twice for same date).
    existing = await _get_instalment_tx(conn, sip_id, date_to_run)
    if existing and existing["status"] == "completed":
        await set_next_due(date_to_run)
        results.append(_row_to_instalment(existing))
        return results, events

    try:
        quote = _quote_for_sip(sip)
        inst = await _upsert_instalment_tx(
            conn,
            sip_id=sip_id,
            user_id=user_id,
            due_date=date_to_run,
            status="completed",
            amount_inr=str(quote.amount_inr),
            grams=str(quote.grams),
            price_per_gram=str(quote.price_per_gram),
        )
        await set_next_due(date_to_run)
        events.append((user_id, "sip.instalment.completed", {
            "sip_id": sip_id,
            "due_date": date_to_run.isoformat(),
            "amount": str(quote.amount_inr),
            "grams": str(quote.grams),
        }))
        results.append(inst)

    except PriceSourceError as exc:
        # Hold as pending — do NOT advance next_due
        inst = await _upsert_instalment_tx(
            conn,
            sip_id=sip_id,
            user_id=user_id,
            due_date=date_to_run,
            status="pending",
            note=str(exc),
        )
        events.append((user_id, "sip.instalment.pending", {
            "sip_id": sip_id,
            "due_date": date_to_run.isoformat(),
            "reason": str(exc),
        }))
        results.append(inst)

    except GoldCalculationError as exc:
        inst = await _upsert_instalment_tx(
            conn,
            sip_id=sip_id,
            user_id=user_id,
            due_date=date_to_run,
            status="skipped",
            note=f"Calculation error: {exc}",
        )
        await set_next_due(date_to_run)
        events.append((user_id, "sip.instalment.skipped", {
            "sip_id": sip_id, "due_date": date_to_run.isoformat(),
            "note": str(exc),
        }))
        results.append(inst)

    return results, events


async def run_all_due_instalments(as_of: datetime.date) -> list[InstalmentResponse]:
    """
    Run due instalments for every active SIP as of `as_of`.
    The caller passes the date so the scheduler and the demo clock are in sync.
    """
    async with get_db() as conn:
        rows = await conn.execute_fetchall(
            "SELECT id FROM sips WHERE status = 'active'"
        )
    all_results = []
    for row in rows:
        results = await run_due_instalments(row["id"], as_of)
        all_results.extend(results)
    return all_results


# ---------------------------------------------------------------------------
# Private DB helpers
# ---------------------------------------------------------------------------

async def _fetch_sip(sip_id: int):
    async with get_db() as conn:
        rows = await conn.execute_fetchall(
            "SELECT * FROM sips WHERE id = ?", (sip_id,)
        )
    return rows[0]


async def _get_instalment_tx(conn, sip_id: int, due_date: datetime.date):
    rows = await conn.execute_fetchall(
        "SELECT * FROM sip_instalments WHERE sip_id = ? AND due_date = ?",
        (sip_id, due_date.isoformat()),
    )
    return rows[0] if rows else None


async def _upsert_instalment_tx(
    conn,
    sip_id: int,
    user_id: str,
    due_date: datetime.date,
    status: str,
    amount_inr: Optional[str] = None,
    grams: Optional[str] = None,
    price_per_gram: Optional[str] = None,
    note: Optional[str] = None,
) -> InstalmentResponse:
    """
    Insert or update one instalment row inside the caller's transaction.
    Never commits — the caller owns the BEGIN IMMEDIATE transaction.
    """
    executed_at = (
        datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        if status == "completed" else None
    )
    await conn.execute(
        """
        INSERT INTO sip_instalments
            (sip_id, user_id, due_date, status, amount_inr, grams,
             price_per_gram, note, executed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(sip_id, due_date) DO UPDATE SET
            status        = excluded.status,
            amount_inr    = excluded.amount_inr,
            grams         = excluded.grams,
            price_per_gram = excluded.price_per_gram,
            note          = excluded.note,
            executed_at   = excluded.executed_at
        """,
        (sip_id, user_id, due_date.isoformat(), status,
         amount_inr, grams, price_per_gram, note, executed_at),
    )
    rows = await conn.execute_fetchall(
        "SELECT * FROM sip_instalments WHERE sip_id = ? AND due_date = ?",
        (sip_id, due_date.isoformat()),
    )
    return _row_to_instalment(rows[0])
