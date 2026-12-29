"""
Chat handler — stateless.

Takes a message + user context, runs intent detection, executes the
appropriate action (or none), and returns a plain-text reply plus any
structured data the frontend needs to render (quote card, SIP card, etc.).

The frontend is responsible for:
  - Holding the active quote_id between turns.
  - Sending quote_id back when the user confirms a purchase.
  - Sending sip_id when the user confirms SIP creation.

This module never reads or writes the database directly — it calls the
existing functions from purchases.py and sips.py.

ACTION FIELD
------------
The response always carries an `action` string so the frontend knows
what to render:
  none            plain reply, nothing to render
  show_quote      render a quote card (data in `quote` field)
  purchase_done   render a success message (data in `purchase` field)
  show_sip_form   pre-fill the SIP creation form
  sip_done        SIP created (data in `sip` field)
  show_sip_list   render the SIP list (frontend fetches GET /sips itself)
"""

import logging
import uuid
from typing import Any, Optional

from app.events import record
from app.intent import ParsedIntent, detect_intent
from app.models import QuoteResponse, PurchaseResponse, SipResponse
from app.money import GoldCalculationError
from app.purchases import confirm_purchase, create_quote
from app.sips import SipError, create_sip, list_sips, pause_sip, cancel_sip
from config import GOLD_PRICE_PER_GRAM

logger = logging.getLogger("goldbot.chat")


# ---------------------------------------------------------------------------
# Request / response shapes (not Pydantic — just dicts for the route layer)
# ---------------------------------------------------------------------------

# ChatRequest fields expected by the route:
#   user_id    : str
#   message    : str
#   quote_id   : int | None   (present when user is confirming a purchase)
#   sip_id     : int | None   (present when user is confirming SIP pause/cancel)

# ChatResponse fields:
#   reply      : str          (shown in the chat bubble)
#   action     : str          (see ACTION FIELD above)
#   quote      : dict | None
#   purchase   : dict | None
#   sip        : dict | None
#   intent     : str          (for debugging / AI disclosure)
#   source     : str          ("llm" or "rules")


def _resp(reply: str, action: str = "none", **kwargs) -> dict:
    return {
        "reply": reply,
        "action": action,
        "quote": None,
        "purchase": None,
        "sip": None,
        **kwargs,
    }


# ---------------------------------------------------------------------------
# Reply builders for each intent
# ---------------------------------------------------------------------------

async def _handle_buy_gold(
    parsed: ParsedIntent, user_id: str
) -> dict:
    amount_raw = parsed.amount
    if not amount_raw:
        return _resp(
            "How much would you like to invest? "
            "You can buy gold for as little as ₹10 and up to ₹50,000."
        )
    try:
        quote = await create_quote(user_id, amount_raw, str(uuid.uuid4()))
    except GoldCalculationError as exc:
        return _resp(f"I couldn't create a quote: {exc}")

    reply = (
        f"Here's your quote for ₹{quote.amount_inr}:\n"
        f"• Gold value (ex-GST): ₹{quote.gold_value_inr}\n"
        f"• GST (3%): ₹{quote.gst_inr}\n"
        f"• Gold you receive: {quote.grams} g\n"
        f"• Price: ₹{quote.price_per_gram}/g\n\n"
        f"Would you like to confirm this purchase?"
    )
    return _resp(reply, action="show_quote", quote=quote.model_dump())


async def _handle_confirm(
    parsed: ParsedIntent, user_id: str, quote_id: Optional[int]
) -> dict:
    if quote_id is None:
        return _resp(
            "It looks like there's no active quote to confirm. "
            "Please tell me how much gold you'd like to buy first.",
            action="none",
        )
    try:
        purchase = await confirm_purchase(user_id, quote_id, str(uuid.uuid4()))
    except GoldCalculationError as exc:
        # Covers: already confirmed, wrong user, quote not found
        err = str(exc)
        if "already been used" in err:
            return _resp(
                "That quote has already been used. "
                "Would you like a fresh quote?"
            )
        if "not found" in err:
            return _resp(
                "That quote has expired or doesn't exist. "
                "Would you like a new quote?"
            )
        return _resp(f"Purchase could not be completed: {err}")

    reply = (
        f"✅ Purchase confirmed!\n"
        f"You bought {purchase.grams} g of gold for ₹{purchase.amount_inr}."
    )
    return _resp(reply, action="purchase_done", purchase=purchase.model_dump())


async def _handle_sip_create(
    parsed: ParsedIntent, user_id: str
) -> dict:
    if not parsed.amount or not parsed.frequency:
        missing = []
        if not parsed.amount:
            missing.append("amount")
        if not parsed.frequency:
            missing.append("frequency (daily / weekly / monthly)")
        return _resp(
            f"To set up a SIP I need a bit more: {', '.join(missing)}. "
            f"For example: 'Set up a monthly SIP of ₹500'."
        )

    from app.clock import today
    start = parsed.start_date or today().isoformat()

    try:
        sip = await create_sip(
            user_id, parsed.amount, parsed.frequency, start, str(uuid.uuid4())
        )
    except SipError as exc:
        err = str(exc)
        if "past" in err:
            return _resp(
                f"That start date is in the past. "
                f"I've used today ({start}) instead — "
                f"would you like to confirm a {parsed.frequency} SIP of ₹{parsed.amount}?",
                action="show_sip_form",
            )
        return _resp(f"Couldn't create SIP: {err}")

    reply = (
        f"✅ SIP created!\n"
        f"₹{sip.amount_inr} {sip.frequency}, first instalment on {sip.next_due}."
    )
    return _resp(reply, action="sip_done", sip=sip.model_dump())


async def _handle_sip_manage(
    parsed: ParsedIntent, user_id: str, sip_id: Optional[int]
) -> dict:
    action = parsed.sip_action

    if action == "list" or action is None:
        sips = await list_sips(user_id)
        if not sips:
            return _resp("You don't have any SIPs yet. Would you like to create one?")
        lines = [
            f"• SIP #{s.sip_id}: ₹{s.amount_inr} {s.frequency} — {s.status} "
            f"(next: {s.next_due})"
            for s in sips
        ]
        return _resp(
            "Your SIPs:\n" + "\n".join(lines),
            action="show_sip_list",
        )

    if action in ("pause", "cancel"):
        active_sips = await list_sips(user_id)
        eligible = [
            s for s in active_sips
            if (action == "pause" and s.status == "active")
            or (action == "cancel" and s.status in ("active", "paused"))
        ]

        if not eligible:
            return _resp(f"You have no SIPs that can be {action}d right now.")

        if sip_id is None and len(eligible) > 1:
            lines = [
                f"• SIP #{s.sip_id}: ₹{s.amount_inr} {s.frequency} ({s.status})"
                for s in eligible
            ]
            return _resp(
                f"You have {len(eligible)} SIPs that can be {action}d. "
                f"Which one?\n" + "\n".join(lines),
                action="show_sip_list",
            )

        target_id = sip_id or eligible[0].sip_id
        try:
            if action == "pause":
                updated = await pause_sip(user_id, target_id)
            else:
                updated = await cancel_sip(user_id, target_id)
        except SipError as exc:
            return _resp(f"Could not {action} SIP: {exc}")

        return _resp(
            f"SIP #{updated.sip_id} (₹{updated.amount_inr} {updated.frequency}) "
            f"is now {updated.status}.",
            action="show_sip_list",
        )

    return _resp("I'm not sure what you'd like to do with your SIP. "
                 "You can pause, cancel, or list your SIPs.")


def _handle_gold_info(parsed: ParsedIntent) -> dict:
    price = GOLD_PRICE_PER_GRAM
    if parsed.amount:
        from decimal import Decimal
        from app.money import calculate_quote, parse_amount
        try:
            amount = parse_amount(parsed.amount)
            q = calculate_quote(amount, price)
            return _resp(
                f"For ₹{q.amount_inr} you'd get {q.grams} g of gold "
                f"(gold value ₹{q.gold_value_inr}, GST ₹{q.gst_inr}) "
                f"at today's price of ₹{price}/g."
            )
        except GoldCalculationError as exc:
            return _resp(str(exc))
    return _resp(
        f"Today's gold price is ₹{price} per gram. "
        f"You can invest between ₹10 and ₹50,000 at a time."
    )


def _handle_investment_advice() -> dict:
    return _resp(
        "Gold can be part of a diversified portfolio — it tends to hold value "
        "during market stress and acts as a hedge against currency depreciation. "
        "That said, it doesn't pay dividends or interest, and prices can fall too. "
        "Whether it suits you depends on your goals and time horizon. "
        "I can't predict returns or tell you what to do with your money — "
        "that's worth discussing with a registered financial adviser. "
        "What I can do is help you buy gold digitally if you've already decided."
    )


def _handle_itr() -> dict:
    return _resp(
        "For accurate ITR filing deadlines, please check the official "
        "Income Tax portal: https://www.incometax.gov.in\n"
        "Dates change each year and I don't want to give you a wrong one."
    )


def _handle_unrelated() -> dict:
    return _resp(
        "I'm a gold investment assistant — I can help you buy digital gold, "
        "set up a Gold SIP, or answer questions about gold prices. "
        "I'm not able to help with that request."
    )


def _handle_unsafe() -> dict:
    return _resp(
        "I can't process that request. "
        "I'm here to help with gold purchases and SIPs only."
    )


def _handle_unclear() -> dict:
    return _resp(
        "I didn't quite catch that. I can help you:\n"
        "• Buy gold (e.g. 'Buy gold worth ₹500')\n"
        "• Set up a SIP (e.g. 'Monthly SIP of ₹1000')\n"
        "• Check the gold price\n"
        "• Manage your existing SIPs\n"
        "What would you like to do?"
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def handle_chat(
    user_id: str,
    message: str,
    quote_id: Optional[int] = None,
    sip_id: Optional[int] = None,
) -> dict:
    """
    Detect intent and dispatch to the appropriate handler.
    Returns a dict matching the ChatResponse shape.
    """
    parsed = await detect_intent(message)
    record(user_id, "chat.intent", {
        "intent": parsed.intent,
        "source": parsed.source,
        "amount": parsed.amount,
    })

    intent = parsed.intent

    if intent == "unsafe":
        result = _handle_unsafe()
    elif intent == "unrelated":
        result = _handle_unrelated()
    elif intent == "itr_query":
        result = _handle_itr()
    elif intent == "investment_advice":
        result = _handle_investment_advice()
    elif intent == "gold_info":
        result = _handle_gold_info(parsed)
    elif intent in ("buy_gold", "buy_gold_no_amount"):
        result = await _handle_buy_gold(parsed, user_id)
    elif intent == "confirm_purchase":
        result = await _handle_confirm(parsed, user_id, quote_id)
    elif intent == "confirm_no_quote":
        result = _resp(
            "There's no active quote to confirm. "
            "Tell me how much gold you'd like to buy and I'll get you a quote."
        )
    elif intent == "sip_create":
        result = await _handle_sip_create(parsed, user_id)
    elif intent == "sip_create_partial":
        result = await _handle_sip_create(parsed, user_id)
    elif intent == "sip_manage":
        result = await _handle_sip_manage(parsed, user_id, sip_id)
    else:
        result = _handle_unclear()

    result["intent"] = parsed.intent
    result["source"] = parsed.source
    return result
