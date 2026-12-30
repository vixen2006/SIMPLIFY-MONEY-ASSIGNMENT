"""
Chat handler — per-user memory with newest-first priority.

Memory (stored in SQLite via app/memory.py):
  - chat history: the last 5 exchanges are given to the LLM as context in
    normal chronological order (oldest first).
  - pending action: one per user — kind (buy | sip), amount, frequency,
    start date, latest quote_id, and a status.

Priority rules (applied identically by the LLM path and the rules fallback):
  - The current message always overrides older messages and pending fields.
  - Missing details are filled from the most recent earlier message that has
    them (the pending action holds those details).
  - "buy for 10" then "make it 20" -> a NEW quote for 20 is created; the old
    quote is never confirmed.
  - A topic change ("what was the price?") is answered on its own without
    forcing the pending purchase into it.
  - "cancel", "no", "rehne do" clear the pending action.
  - An error keeps the pending action so the user can say "try again".
  - The pending action is cleared only after success or cancel.
  - Nothing is bought and no SIP is created without the latest details being
    confirmed; prices and final amounts always come from code (money.py).

The pending action lives on the server per user_id. The frontend may still
send quote_id, but the server's pending quote is authoritative.

ACTION FIELD
------------
  none            plain reply, nothing to render
  show_quote      render a quote card (data in `quote` field)
  purchase_done   render a success message (data in `purchase` field)
  show_sip_form   pre-fill the SIP creation form
  sip_done        SIP created (data in `sip` field)
  show_sip_list   render the SIP list (frontend fetches GET /sips itself)
"""

import logging
import random
import re
import uuid
from typing import Any, Optional

from app.clock import today
from app.events import record
from app.intent import ParsedIntent, chat_context, detect_intent
from app.memory import (
    add_message,
    clear_pending,
    get_history,
    get_pending,
    save_pending,
)
from app.models import QuoteResponse, PurchaseResponse, SipResponse
from app.money import GoldCalculationError
from app.prices import PriceSourceError, get_price
from app.purchases import confirm_purchase, create_quote
from app.sips import SipError, create_sip, list_sips, pause_sip, cancel_sip
from config import GST_RATE, MAX_PURCHASE_INR, MIN_PURCHASE_INR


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
# Identity & tone helpers (all wording stays in code, never LLM free-text)
# ---------------------------------------------------------------------------

_INTRO_GREETINGS = [
    "Hey, I'm Penny — I help with gold prices, purchases, and SIPs. What can I do for you?",
    "Hi! I'm Penny. Need today's gold price, a quick quote, or a Gold SIP?",
    "Hey there, Penny here! I can check gold rates, help you buy digital gold, or set up a SIP. Where should we start?",
]

_INTRO_PREFIXES = [
    "Hey, I'm Penny! ",
    "Hi there — I'm Penny. ",
    "Penny here! ",
]

_WHO_ARE_YOU_REPLIES = [
    "I'm Penny, your digital gold assistant. I help with live prices, purchases, and Gold SIPs.",
    "Call me Penny! I'm here to check gold prices, walk you through purchases, and manage your SIPs.",
    "I'm Penny — think of me as your go-to helper for gold prices, digital gold buying, and SIPs.",
]

_WHO_ARE_YOU_MARKERS = (
    "who are you", "what's your name", "whats your name",
    "what is your name", "your name", "kaun ho", "tum kaun", "naam kya",
)


def _is_identity_question(message: str) -> bool:
    low = message.lower()
    return any(m in low for m in _WHO_ARE_YOU_MARKERS)


def _tone_lead(tone: str, kind: str) -> str:
    """Short, natural register lead-in chosen purely in Python."""
    if tone == "anxious":
        return {
            "advice": "Totally fair to pause and check — ",
            "buy": "No rush at all, take a look first: ",
            "sip": "No stress — let's keep it simple. ",
            "info": "Good question, here are the exact numbers: ",
            "error": "Nothing went through, so you're safe — ",
        }.get(kind, "")
    if tone == "excited":
        return {
            "buy": "Love the energy! ",
            "sip": "Awesome, let's get that rolling! ",
            "info": "Fun to check — ",
            "confirm": "Woohoo! ",
        }.get(kind, "")
    if tone == "frustrated":
        return {
            "buy": "Let's make this quick and clear — ",
            "sip": "Sorry for the hassle, here's the quick version: ",
            "error": "No worries, nothing was charged — ",
            "confirm": "Got it sorted — ",
            "info": "Here's the straight answer: ",
        }.get(kind, "")
    if tone == "casual":
        return {
            "buy": "Sure thing! ",
            "info": "Here you go — ",
            "advice": "Fair question! ",
        }.get(kind, "")
    return ""


# ---------------------------------------------------------------------------
# Reply builders for each intent
# ---------------------------------------------------------------------------

def _describe_pending(pending: dict) -> str:
    if pending.get("kind") == "sip":
        bits = []
        if pending.get("amount"):
            bits.append(f"₹{pending['amount']}")
        if pending.get("frequency"):
            bits.append(str(pending["frequency"]))
        return (" ".join(bits) + " SIP").strip() if bits else "SIP"
    if pending.get("amount"):
        return f"₹{pending['amount']} gold purchase"
    return "gold purchase"


def _ask_amount_reply(tone: str) -> dict:
    lead = _tone_lead(tone, "buy")
    return _resp(
        lead + random.choice([
            "How much were you thinking? You can buy anywhere from ₹10 to ₹50,000.",
            "Sure — what amount would you like a quote for? Limits are ₹10 to ₹50,000.",
            "Tell me the rupee amount (between ₹10 and ₹50,000) and I'll pull up a quote.",
        ])
    )


async def _make_buy_quote(user_id: str, amount_raw: str, tone: str) -> dict:
    """Create a NEW quote for amount_raw and make it the pending buy action."""
    try:
        quote = await create_quote(user_id, amount_raw, str(uuid.uuid4()))
    except GoldCalculationError as exc:
        # An error must not erase the pending action: keep the amount for retry.
        await save_pending(user_id, "buy", amount=amount_raw, status="error")
        lead = _tone_lead(tone, "error")
        return _resp(
            f"{lead}Couldn't create that quote: {exc} "
            "Your amount is saved — say 'try again' or tell me a different amount."
        )
    except PriceSourceError as exc:
        await save_pending(user_id, "buy", amount=amount_raw, status="error")
        lead = _tone_lead(tone, "error")
        return _resp(
            f"{lead}Couldn't create that quote: {exc} "
            "Your amount is saved — say 'try again' once the price source is back."
        )

    await save_pending(
        user_id, "buy", amount=quote.amount_inr, quote_id=quote.quote_id, status="quoted"
    )
    lead = _tone_lead(tone, "buy")
    closing = random.choice([
        "Want to go ahead and confirm this?",
        "Does that look good to confirm?",
        "Ready to lock this in, or want to adjust the amount?",
    ])
    reply = (
        f"{lead}Here's your quote for ₹{quote.amount_inr}:\n"
        f"• Gold value (ex-GST): ₹{quote.gold_value_inr}\n"
        f"• GST (3%): ₹{quote.gst_inr}\n"
        f"• Gold you receive: {quote.grams} g\n"
        f"• Price — 24K (99.9%): ₹{quote.price_per_gram}/g\n\n"
        f"{closing}"
    )
    return _resp(reply, action="show_quote", quote=quote.model_dump())


async def _handle_buy_gold(
    parsed: ParsedIntent, user_id: str, pending: Optional[dict] = None
) -> dict:
    pending_buy = pending if pending and pending.get("kind") == "buy" else None
    # Current message wins; fall back to the pending buy's amount if missing.
    amount_raw = parsed.amount or (pending_buy.get("amount") if pending_buy else None)
    if not amount_raw:
        await save_pending(user_id, "buy", status="collecting")
        return _ask_amount_reply(parsed.tone)
    return await _make_buy_quote(user_id, amount_raw, parsed.tone)


async def _confirm_pending_buy(user_id: str, pending: dict, tone: str) -> dict:
    amount = pending.get("amount")
    quote_id = pending.get("quote_id")

    if quote_id is None:
        if not amount:
            return _ask_amount_reply(tone)
        # A previous quote attempt failed -> make a fresh quote. Never purchase here.
        return await _make_buy_quote(user_id, amount, tone)

    try:
        purchase = await confirm_purchase(user_id, quote_id, str(uuid.uuid4()))
    except GoldCalculationError as exc:
        err = str(exc)
        lead = _tone_lead(tone, "error")
        if "already been used" in err:
            await save_pending(user_id, "buy", amount=amount, quote_id=None, status="error")
            return _resp(
                f"{lead}That quote has already been used. "
                f"Say 'try again' for a fresh quote for ₹{amount}, or tell me a new amount."
            )
        if "not found" in err:
            await save_pending(user_id, "buy", amount=amount, quote_id=None, status="error")
            return _resp(
                f"{lead}That quote has expired or doesn't exist. "
                f"Say 'try again' for a fresh quote for ₹{amount}, or tell me a new amount."
            )
        await save_pending(
            user_id, "buy", amount=amount, quote_id=quote_id, status="error"
        )
        return _resp(
            f"{lead}That purchase didn't go through: {err} "
            "Your quote is still pending — say 'try again'."
        )

    await clear_pending(user_id)
    lead = _tone_lead(tone, "confirm")
    reply = random.choice([
        f"{lead}All set! You bought {purchase.grams} g of gold for ₹{purchase.amount_inr}.",
        f"{lead}Done — {purchase.grams} g of gold (₹{purchase.amount_inr}) is now in your ledger.",
        f"{lead}Purchase confirmed: {purchase.grams} g for ₹{purchase.amount_inr}.",
    ])
    return _resp(reply, action="purchase_done", purchase=purchase.model_dump())


async def _confirm_pending_sip(user_id: str, pending: dict, tone: str) -> dict:
    amount = pending.get("amount")
    frequency = pending.get("frequency")
    start_date = pending.get("start_date")
    if not amount or not frequency:
        missing = []
        if not amount:
            missing.append("an amount")
        if not frequency:
            missing.append("how often (daily, weekly, or monthly)")
        lead = _tone_lead(tone, "sip")
        return _resp(
            f"{lead}Just need {' and '.join(missing)} to set up your SIP — "
            f"for example, 'monthly SIP of ₹500'."
        )
    return await _execute_sip(user_id, amount, frequency, start_date, tone)


async def _execute_sip(
    user_id: str,
    amount: str,
    frequency: str,
    start_date: Optional[str],
    tone: str,
) -> dict:
    """Create a SIP from confirmed details; on error keep the pending action."""
    start = start_date or today().isoformat()
    try:
        sip = await create_sip(
            user_id, amount, frequency, start, str(uuid.uuid4())
        )
    except SipError as exc:
        err = str(exc)
        lead = _tone_lead(tone, "error")
        if "past" in err:
            # Keep the pending SIP (amount + frequency) but drop the bad date so
            # "try again" / "yes" can start it from today without re-asking.
            await save_pending(
                user_id, "sip", amount=amount, frequency=frequency,
                start_date=None, status="error",
            )
            return _resp(
                f"{lead}That start date is in the past, so I can start it from today "
                f"({today().isoformat()}) instead. Say 'yes' or 'try again' to go with "
                f"a {frequency} SIP of ₹{amount}.",
                action="show_sip_form",
            )
        await save_pending(
            user_id, "sip", amount=amount, frequency=frequency,
            start_date=start_date, status="error",
        )
        return _resp(
            f"{lead}Couldn't create that SIP: {err} "
            "Your details are saved — say 'try again' or change the amount or frequency."
        )

    await clear_pending(user_id)
    lead = _tone_lead(tone, "sip")
    reply = random.choice([
        f"{lead}SIP is live — ₹{sip.amount_inr} {sip.frequency}, first instalment due {sip.next_due}.",
        f"{lead}All set! Your {sip.frequency} SIP of ₹{sip.amount_inr} starts {sip.next_due}.",
    ])
    return _resp(reply, action="sip_done", sip=sip.model_dump())


def _sip_confirm_summary(
    amount: str, frequency: str, start_date: Optional[str], tone: str
) -> dict:
    start = start_date or today().isoformat()
    lead = _tone_lead(tone, "sip")
    return _resp(
        f"{lead}Please confirm: a {frequency} SIP of ₹{amount} starting {start}. "
        "Say 'yes' to set it up, or 'cancel' to drop it."
    )


async def _handle_confirm(
    parsed: ParsedIntent,
    user_id: str,
    pending: Optional[dict] = None,
    quote_id: Optional[int] = None,
) -> dict:
    # NOTE: the client-supplied quote_id is intentionally ignored. The server's
    # pending action is the source of truth, so a stale quote id (after a
    # changed amount, a cancel, or a second "yes") can never be confirmed.
    if pending is None:
        lead = _tone_lead(parsed.tone, "error")
        return _resp(
            lead + random.choice([
                "There's no active quote to confirm yet — how much gold would you like to buy?",
                "There's no pending quote to confirm right now — what would you like to buy?",
            ]),
            action="none",
        )
    if pending.get("kind") == "buy":
        return await _confirm_pending_buy(user_id, pending, parsed.tone)
    return await _confirm_pending_sip(user_id, pending, parsed.tone)


async def _handle_sip_create(
    parsed: ParsedIntent, user_id: str, pending: Optional[dict] = None
) -> dict:
    prior = pending if pending and pending.get("kind") == "sip" else None

    # Priority: current message overrides; missing details come from the
    # pending SIP (the most recent earlier message that had them).
    amount = parsed.amount or (prior.get("amount") if prior else None)
    frequency = parsed.frequency or (prior.get("frequency") if prior else None)
    start_date = parsed.start_date or (prior.get("start_date") if prior else None)

    if not amount or not frequency:
        await save_pending(
            user_id, "sip", amount=amount, frequency=frequency,
            start_date=start_date, status="collecting",
        )
        missing = []
        if not amount:
            missing.append("an amount")
        if not frequency:
            missing.append("how often (daily, weekly, or monthly)")
        lead = _tone_lead(parsed.tone, "sip")
        return _resp(
            f"{lead}Just need {' and '.join(missing)} to set up your SIP — "
            f"for example, 'monthly SIP of ₹500'."
        )

    # Every SIP, even a complete one-turn request, must be explicitly confirmed
    # with "yes" before it is created.
    await save_pending(
        user_id, "sip", amount=amount, frequency=frequency,
        start_date=start_date, status="confirm",
    )
    return _sip_confirm_summary(amount, frequency, start_date, parsed.tone)


async def _handle_modify(
    parsed: ParsedIntent, user_id: str, pending: Optional[dict]
) -> dict:
    if pending is None:
        return _resp(
            "There's nothing pending to change yet — tell me what you'd like to buy "
            "or set up a SIP for."
        )

    if pending.get("kind") == "buy":
        if not parsed.amount:
            return _resp("What amount would you like to buy instead?")
        # Current message wins: always a NEW quote. The old quote is abandoned
        # and is never confirmed.
        return await _make_buy_quote(user_id, parsed.amount, parsed.tone)

    # Pending SIP: update only the fields stated in the current message.
    amount = parsed.amount or pending.get("amount")
    frequency = parsed.frequency or pending.get("frequency")
    start_date = parsed.start_date or pending.get("start_date")
    if not amount or not frequency:
        await save_pending(
            user_id, "sip", amount=amount, frequency=frequency,
            start_date=start_date, status="collecting",
        )
        missing = []
        if not amount:
            missing.append("an amount")
        if not frequency:
            missing.append("how often (daily, weekly, or monthly)")
        lead = _tone_lead(parsed.tone, "sip")
        return _resp(
            f"{lead}Just need {' and '.join(missing)} to set up your SIP — "
            f"for example, 'monthly SIP of ₹500'."
        )
    await save_pending(
        user_id, "sip", amount=amount, frequency=frequency,
        start_date=start_date, status="confirm",
    )
    return _sip_confirm_summary(amount, frequency, start_date, parsed.tone)


async def _handle_retry(
    parsed: ParsedIntent, user_id: str, pending: Optional[dict]
) -> dict:
    if pending is None:
        return _resp("There's nothing to retry right now — what would you like to do?")

    if pending.get("kind") == "buy":
        amount = pending.get("amount")
        if not amount:
            return _ask_amount_reply(parsed.tone)
        if pending.get("status") == "error" and pending.get("quote_id"):
            return await _confirm_pending_buy(user_id, pending, parsed.tone)
        # Retry a failed quote (or refresh a quote) -> fresh quote, never a purchase.
        return await _make_buy_quote(user_id, amount, parsed.tone)

    # Pending SIP
    amount = pending.get("amount")
    frequency = pending.get("frequency")
    if not amount or not frequency:
        return await _handle_sip_create(
            ParsedIntent(
                intent="sip_create_partial", amount=amount, frequency=frequency,
                start_date=pending.get("start_date"), tone=parsed.tone,
            ),
            user_id, pending,
        )
    if pending.get("status") == "error":
        # Retry shows the saved details again and still requires an explicit
        # "yes" before creating the SIP.
        await save_pending(
            user_id, "sip", amount=amount, frequency=frequency,
            start_date=pending.get("start_date"), status="confirm",
        )
    return _sip_confirm_summary(amount, frequency, pending.get("start_date"), parsed.tone)


async def _handle_cancel_pending(user_id: str) -> dict:
    existed = await clear_pending(user_id)
    if existed:
        return _resp("No problem — I've cancelled that. Nothing was bought or set up.")
    return _resp(
        "There's nothing pending to cancel. What would you like to do — check gold "
        "prices, buy gold, or set up a SIP?"
    )


_SIP_COMMAND_RE = re.compile(
    r"\b(?:pause|cancel|stop)\s+(?:my\s+)?sip\s*#?\s*(\d+)\b", re.I
)
_SIP_HASH_RE = re.compile(r"\bsip\s*#\s*(\d+)\b", re.I)


async def _handle_sip_manage(
    parsed: ParsedIntent,
    user_id: str,
    sip_id: Optional[int],
    message: str = "",
    pending: Optional[dict] = None,
) -> dict:
    action = parsed.sip_action
    explicit_id: Optional[int] = None

    # Explicit commands like "pause SIP #2" / "cancel SIP #3".
    m = _SIP_COMMAND_RE.search(message)
    if m:
        verb = message[m.start():].lower().split()[0]
        action = "cancel" if verb in ("cancel", "stop") else "pause"
        explicit_id = int(m.group(1))
    else:
        m = _SIP_HASH_RE.search(message)
        if m:
            explicit_id = int(m.group(1))

    # A bare number answers the "which one?" prompt stored as a pending
    # selection (1-based position in the list shown to the user).
    selection_pending = bool(
        pending and pending.get("kind") == "sip"
        and pending.get("status") in ("select_pause", "select_cancel")
    )
    selection_index: Optional[int] = None
    if selection_pending and re.fullmatch(r"\s*\d+\s*", message):
        selection_index = int(message.strip())
        if action is None:
            action = "pause" if pending.get("status") == "select_pause" else "cancel"

    if action == "list" or action is None:
        sips = await list_sips(user_id)
        if not sips:
            return _resp(random.choice([
                "You don't have any SIPs yet — want to start one?",
                "No SIPs on your account right now. Let me know if you'd like to set one up!",
            ]))
        lines = [
            f"• SIP #{s.sip_id}: ₹{s.amount_inr} {s.frequency} — {s.status} "
            f"(next: {s.next_due})"
            for s in sips
        ]
        return _resp(
            "Here are your SIPs:\n" + "\n".join(lines),
            action="show_sip_list",
        )

    if action in ("pause", "cancel"):
        my_sips = await list_sips(user_id)
        eligible = [
            s for s in my_sips
            if (action == "pause" and s.status == "active")
            or (action == "cancel" and s.status in ("active", "paused"))
        ]

        if explicit_id is not None:
            # Ownership/status is enforced by pause_sip/cancel_sip, which
            # filter on user_id; a foreign SIP id fails there.
            target_id = explicit_id
        elif selection_index is not None:
            if not eligible:
                return _resp(f"You have no SIPs that can be {action}d right now.")
            if not (1 <= selection_index <= len(eligible)):
                lines = [
                    f"{i}. SIP #{s.sip_id}: ₹{s.amount_inr} {s.frequency} ({s.status})"
                    for i, s in enumerate(eligible, start=1)
                ]
                return _resp(
                    f"Please choose a number from 1 to {len(eligible)}:\n"
                    + "\n".join(lines),
                    action="show_sip_list",
                )
            target_id = eligible[selection_index - 1].sip_id
        else:
            if not eligible:
                return _resp(f"You have no SIPs that can be {action}d right now.")
            if sip_id is None and len(eligible) > 1:
                lines = [
                    f"{i}. SIP #{s.sip_id}: ₹{s.amount_inr} {s.frequency} ({s.status})"
                    for i, s in enumerate(eligible, start=1)
                ]
                await save_pending(
                    user_id, "sip", status=f"select_{action}"
                )
                return _resp(
                    f"You have {len(eligible)} SIPs that can be {action}d — which one? "
                    f"Reply with a number (e.g. '1') or '{action} SIP #<id>'.\n"
                    + "\n".join(lines),
                    action="show_sip_list",
                )
            target_id = sip_id or eligible[0].sip_id

        try:
            if action == "pause":
                updated = await pause_sip(user_id, target_id)
            else:
                updated = await cancel_sip(user_id, target_id)
        except SipError as exc:
            lead = _tone_lead(parsed.tone, "error")
            return _resp(f"{lead}Could not {action} that SIP: {exc}")

        if selection_pending:
            await clear_pending(user_id)
        return _resp(
            f"Done — SIP #{updated.sip_id} (₹{updated.amount_inr} {updated.frequency}) "
            f"is now {updated.status}.",
            action="show_sip_list",
        )

    return _resp("Not sure what you'd like to change — I can pause, cancel, or list your SIPs.")


def _handle_gold_info(parsed: ParsedIntent) -> dict:
    try:
        price = get_price()
    except PriceSourceError as exc:
        return _resp(f"{_tone_lead(parsed.tone, 'error')}{exc}")
    lead = _tone_lead(parsed.tone, "info")
    if parsed.amount:
        from app.money import calculate_quote, parse_amount
        try:
            amount = parse_amount(parsed.amount)
            q = calculate_quote(amount, price)
            return _resp(
                f"{lead}" + random.choice([
                    f"₹{q.amount_inr} gets you {q.grams} g of 24K (99.9%) gold right now (₹{q.gold_value_inr} gold + ₹{q.gst_inr} GST at ₹{price}/g).",
                    f"At today's 24K (99.9%) rate of ₹{price}/g, ₹{q.amount_inr} comes out to {q.grams} g — that's ₹{q.gold_value_inr} gold and ₹{q.gst_inr} GST.",
                ])
            )
        except GoldCalculationError as exc:
            return _resp(f"{_tone_lead(parsed.tone, 'error')}{exc}")
    return _resp(
        f"{lead}" + random.choice([
            f"Today's 24K (99.9%) gold price is ₹{price}/g. You can buy anywhere from ₹10 to ₹50,000.",
            f"24K (99.9%) gold is at ₹{price} per gram right now — purchases work from ₹10 up to ₹50,000.",
        ])
    )


def _handle_investment_advice(parsed: ParsedIntent) -> dict:
    lead = _tone_lead(parsed.tone, "advice")
    if parsed.tone == "anxious":
        return _resp(
            f"{lead}gold has historically been a popular hedge during shaky markets, "
            "but it isn't risk-free — prices can still dip, and it doesn't pay interest or dividends. "
            "Whether it fits you comes down to your comfort level and time horizon, "
            "so a registered financial adviser is best for personal advice. "
            "If you do want to check the price or start small, I'm here."
        )
    return _resp(
        f"{lead}gold can help diversify a portfolio and often holds up well during market stress, "
        "though it doesn't earn interest or dividends and prices can go down too. "
        "I can't predict returns or give personal advice — a registered financial adviser can help with that. "
        "If you've already decided to invest, I can get you a quote or set up a SIP."
    )


def _handle_itr() -> dict:
    return _resp(random.choice([
        "ITR deadlines change each year, so I don't want to guess — check the official Income Tax portal: https://www.incometax.gov.in",
        "For exact ITR filing dates, head to https://www.incometax.gov.in — better to get it straight from the source!",
    ]))


_SMALLTALK_GREETING_REPLIES = [
    "Hey! Doing well — ask me about gold prices, buying digital gold, or setting up a SIP.",
    "Hi there! Whenever you're ready, I can help with gold rates, purchase quotes, or Gold SIPs.",
    "Hello! Ready when you are for gold prices, digital gold purchases, or SIPs.",
]

_SMALLTALK_THANKS_REPLIES = [
    "You're welcome! Let me know if you want to check gold prices, buy gold, or manage a SIP.",
    "Anytime! I'm here for gold prices, digital gold quotes, and SIPs.",
    "Glad that helped! Reach out anytime for gold rates, purchases, or SIPs.",
]

_SMALLTALK_CASUAL_REPLIES = [
    "Haha, nice! When you're ready, I can help with gold prices, buying gold, or SIPs.",
    "Good one! I'm here whenever you need a gold price, purchase quote, or Gold SIP.",
    "Always up for a quick chat — and for gold rates, digital gold purchases, or SIPs.",
]


def _handle_smalltalk(
    message: str = "",
    is_first_message: Optional[bool] = None,
    tone: str = "neutral",
) -> dict:
    low = message.lower()
    if _is_identity_question(message):
        return _resp(random.choice(_WHO_ARE_YOU_REPLIES))
    if any(w in low for w in ("thank", "thx", "shukriya")):
        return _resp(random.choice(_SMALLTALK_THANKS_REPLIES))
    if any(w in low for w in ("lol", "haha")):
        if is_first_message is True:
            return _resp(random.choice(_INTRO_GREETINGS))
        return _resp(random.choice(_SMALLTALK_CASUAL_REPLIES))
    # Greetings: introduce Penny on first turn (or when no prior context is provided)
    if is_first_message is not False:
        return _resp(random.choice(_INTRO_GREETINGS))
    if tone == "casual":
        return _resp(random.choice(_SMALLTALK_GREETING_REPLIES))
    return _resp(random.choice(_SMALLTALK_GREETING_REPLIES))


def _handle_gold_bare() -> dict:
    return _resp(random.choice([
        "Want to check today's gold price, buy some gold, or set up a SIP?",
        "Looking for today's rate, a quick purchase quote, or a Gold SIP?",
    ]))


def _handle_unrelated() -> dict:
    return _resp(random.choice([
        "I'm only built for gold prices, digital gold purchases, and Gold SIPs — that one's outside my lane!",
        "I only handle gold prices, digital gold purchases, and Gold SIPs — that's outside what I can help with.",
    ]))


# ---------------------------------------------------------------------------
# Help & concept explanations (deterministic copy — no LLM, no state changes)
# ---------------------------------------------------------------------------

def _gold_limits() -> tuple[str, str, str]:
    return (
        f"₹{int(MIN_PURCHASE_INR):,}",
        f"₹{int(MAX_PURCHASE_INR):,}",
        f"{(GST_RATE * 100).normalize():f}%",
    )


def _handle_help(parsed: ParsedIntent) -> dict:
    min_buy, max_buy, gst = _gold_limits()
    lead = _tone_lead(parsed.tone, "info")
    return _resp(
        f"{lead}" + (
        "I'm Penny, your digital gold assistant. I can:\n"
        "• Check today's 24K (99.9%) gold price and how many grams an amount gets you\n"
        f"• Give a purchase quote (with {gst} GST) and place a simulated buy after you confirm — {min_buy} to {max_buy}\n"
        "• Set up a Gold SIP (daily, weekly or monthly) and pause, cancel or list your SIPs\n"
        "• Show your ledger and totals\n"
        "I can't sell gold or move real money. Try 'gold price', 'buy gold for 500', or 'monthly SIP of 500'."
        )
    )


def _handle_explain(parsed: ParsedIntent) -> dict:
    topic = parsed.topic
    _, _, gst = _gold_limits()
    lead = _tone_lead(parsed.tone, "info")

    if topic == "sip":
        reply = (
            "A SIP (Systematic Investment Plan) here is a recurring gold purchase — "
            "you choose an amount and a frequency (daily, weekly or monthly). "
            "I ask you to confirm before creating it, and each due instalment buys "
            "24K (99.9%) gold at that day's price. Say 'monthly SIP of 500' to start one."
        )
    elif topic == "digital_gold":
        reply = (
            "Digital gold is fractional 24K (99.9%) gold bought at the live per-gram rate; "
            "your grams are recorded in your ledger here. This app uses simulated purchases — "
            "no real money or gold is moved, and physical gold delivery is not supported. "
            "Say 'buy gold for 500' for a quote."
        )
    elif topic == "24k":
        reply = (
            "24K (99.9%) is the gold purity this app uses — 99.9% pure gold. "
            "All prices, quotes and grams here are for 24K (99.9%) gold; "
            "22K/18K gold or jewellery is not supported."
        )
    elif topic == "gst":
        reply = (
            f"{gst} GST is included in the amount you pay for gold. "
            f"A quote splits your amount into gold value (ex-GST) and {gst} GST, "
            "and the grams you receive are calculated from the gold value only."
        )
    elif topic == "grams":
        reply = (
            "Grams is how much 24K (99.9%) gold you get, rounded down to 4 decimal places. "
            f"It's your gold value (amount after {gst} GST) divided by the price per gram. "
            "A quote shows the exact grams for your amount."
        )
    elif topic == "quotes":
        reply = (
            f"A quote is a fixed breakdown for an amount: gold value (ex-GST), {gst} GST, "
            "grams you'd receive and the price per gram used. Nothing is bought until you "
            "confirm the quote — say 'yes' to confirm or 'cancel' to drop it."
        )
    elif topic == "pause":
        reply = (
            "Pausing a SIP stops its instalments while it's paused — say 'pause SIP #1' "
            "or 'pause my SIP'. There's no resume option in this app yet, "
            "but you can cancel a paused SIP."
        )
    elif topic == "cancel":
        reply = (
            "Cancelling a SIP is permanent — future instalments stop and a cancelled SIP "
            "can't be resumed. Say 'cancel SIP #1' or 'cancel my SIP' to cancel one. "
            "To drop a pending quote or SIP setup instead, just say 'cancel'."
        )
    elif topic == "pause_cancel":
        reply = (
            "You can pause an active SIP (instalments stop while paused; there's no resume "
            "option yet) or cancel a SIP permanently (cancelled SIPs can't be resumed). "
            "Say 'pause SIP #1' or 'cancel SIP #1'. Saying just 'cancel' drops a pending "
            "quote or SIP setup."
        )
    elif topic == "sell":
        reply = (
            "Selling gold is not supported in this app — you can only check prices, "
            "buy simulated 24K (99.9%) digital gold, and manage Gold SIPs. "
            "If you meant cancelling a SIP, say 'cancel SIP #1'."
        )
    else:
        return _resp(
            f"{lead}" + "What would you like me to explain — SIPs, digital gold, 24K, GST, grams, "
            "quotes, or pausing/cancelling a SIP?"
        )
    return _resp(f"{lead}{reply}")


def _handle_unsafe() -> dict:
    return _resp(
        "I can't process that request. "
        "I'm here to help with gold purchases and SIPs only."
    )


def _handle_unclear(tone: str = "neutral") -> dict:
    if tone == "frustrated":
        return _resp(
            "Sorry — I missed what you meant there. Try telling me directly: "
            "a gold price question, an amount to buy (like 'buy ₹500'), or a SIP request."
        )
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

# A bare pronoun / "do it" with a pending action is ambiguous: ask one short
# question instead of guessing (never guess a purchase).
_AMBIGUOUS_IT_RE = re.compile(
    r"^\s*(?:it|this|that|do\s+it|buy\s+it|get\s+it|go\s+ahead\s+with\s+it|same|same\s+thing)\s*[!.?]*\s*$",
    re.I,
)


async def handle_chat(
    user_id: str,
    message: str,
    quote_id: Optional[int] = None,
    sip_id: Optional[int] = None,
    is_first_message: Optional[bool] = None,
) -> dict:
    """
    Detect intent and dispatch to the appropriate handler.
    Returns a dict matching the ChatResponse shape.

    Order of operations:
      1. Load this user's last 5 exchanges and pending action from SQLite.
      2. Store the user's message.
      3. Detect intent with that history + pending action as context.
      4. Dispatch using the pending action (newest message always wins).
      5. Store the assistant's reply.
    """
    history = await get_history(user_id, limit_exchanges=5)
    pending = await get_pending(user_id)
    await add_message(user_id, "user", message)

    with chat_context(history=history, pending=pending):
        parsed = await detect_intent(message)

    # A bare number answering a multi-SIP "which one?" prompt is always a
    # SIP-management selection, even if the LLM classified it differently.
    if (
        pending and pending.get("kind") == "sip"
        and pending.get("status") in ("select_pause", "select_cancel")
        and re.fullmatch(r"\s*\d+\s*", message)
    ):
        parsed = ParsedIntent(
            intent="sip_manage",
            sip_action="pause" if pending["status"] == "select_pause" else "cancel",
            tone=parsed.tone,
            source=parsed.source,
        )

    record(user_id, "chat.intent", {
        "intent": parsed.intent,
        "source": parsed.source,
        "topic": parsed.topic,
        "amount": parsed.amount,
        "tone": parsed.tone,
        "pending_kind": pending.get("kind") if pending else None,
    })

    intent = parsed.intent

    if intent == "unsafe":
        # Pending action is left untouched — an unsafe message cannot confirm
        # or erase anything.
        result = _handle_unsafe()
    elif intent == "help":
        # Read-only: never creates a quote/SIP or touches the pending action.
        result = _handle_help(parsed)
    elif intent == "explain":
        # Read-only: never creates a quote/SIP or touches the pending action.
        result = _handle_explain(parsed)
    elif intent == "smalltalk":
        result = _handle_smalltalk(message, is_first_message=is_first_message, tone=parsed.tone)
    elif intent == "unrelated":
        result = _handle_unrelated()
    elif intent == "gold_bare":
        result = _handle_gold_bare()
    elif intent == "itr_query":
        result = _handle_itr()
    elif intent == "investment_advice":
        result = _handle_investment_advice(parsed)
    elif intent == "gold_info":
        # Topic change: answer the new question without forcing a purchase.
        result = _handle_gold_info(parsed)
    elif intent in ("buy_gold", "buy_gold_no_amount"):
        result = await _handle_buy_gold(parsed, user_id, pending)
    elif intent in ("confirm_purchase", "confirm_no_quote"):
        result = await _handle_confirm(parsed, user_id, pending, quote_id)
    elif intent == "cancel_pending":
        result = await _handle_cancel_pending(user_id)
    elif intent == "retry_pending":
        result = await _handle_retry(parsed, user_id, pending)
    elif intent == "modify_pending":
        result = await _handle_modify(parsed, user_id, pending)
    elif intent in ("sip_create", "sip_create_partial"):
        result = await _handle_sip_create(parsed, user_id, pending)
    elif intent == "sip_manage":
        result = await _handle_sip_manage(parsed, user_id, sip_id, message, pending)
    else:
        if pending is not None and _AMBIGUOUS_IT_RE.match(message):
            result = _resp(
                f"Did you mean to confirm the pending {_describe_pending(pending)} — "
                "say 'yes' to confirm or 'cancel' to drop it?"
            )
        else:
            result = _handle_unclear(parsed.tone)

    # Introduce Penny once on the first turn of a session for non-smalltalk, non-unsafe replies
    if is_first_message is True and intent not in ("smalltalk", "unsafe") and "penny" not in result["reply"].lower():
        result["reply"] = random.choice(_INTRO_PREFIXES) + result["reply"]

    result["intent"] = parsed.intent
    result["source"] = parsed.source

    await add_message(user_id, "assistant", result["reply"])
    return result
