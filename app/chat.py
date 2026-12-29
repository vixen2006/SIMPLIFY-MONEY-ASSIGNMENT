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
import random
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

async def _handle_buy_gold(
    parsed: ParsedIntent, user_id: str
) -> dict:
    amount_raw = parsed.amount
    if not amount_raw:
        lead = _tone_lead(parsed.tone, "buy")
        return _resp(
            lead + random.choice([
                "How much were you thinking? You can buy anywhere from ₹10 to ₹50,000.",
                "Sure — what amount would you like a quote for? Limits are ₹10 to ₹50,000.",
                "Tell me the rupee amount (between ₹10 and ₹50,000) and I'll pull up a quote.",
            ])
        )
    try:
        quote = await create_quote(user_id, amount_raw, str(uuid.uuid4()))
    except GoldCalculationError as exc:
        lead = _tone_lead(parsed.tone, "error")
        return _resp(f"{lead}Couldn't create that quote: {exc}")

    lead = _tone_lead(parsed.tone, "buy")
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
        f"• Price: ₹{quote.price_per_gram}/g\n\n"
        f"{closing}"
    )
    return _resp(reply, action="show_quote", quote=quote.model_dump())


async def _handle_confirm(
    parsed: ParsedIntent, user_id: str, quote_id: Optional[int]
) -> dict:
    if quote_id is None:
        lead = _tone_lead(parsed.tone, "error")
        return _resp(
            lead + random.choice([
                "There's no active quote to confirm yet — tell me how much gold you'd like to buy first.",
                "I don't have a quote open right now. Share an amount and I'll pull one up for you.",
            ]),
            action="none",
        )
    try:
        purchase = await confirm_purchase(user_id, quote_id, str(uuid.uuid4()))
    except GoldCalculationError as exc:
        err = str(exc)
        lead = _tone_lead(parsed.tone, "error")
        if "already been used" in err:
            return _resp(
                f"{lead}That quote has already been used. Want me to pull up a fresh quote?"
            )
        if "not found" in err:
            return _resp(
                f"{lead}That quote has expired or doesn't exist. Want a new quote?"
            )
        return _resp(f"{lead}That purchase didn't go through: {err}")

    lead = _tone_lead(parsed.tone, "confirm")
    reply = random.choice([
        f"{lead}All set! You bought {purchase.grams} g of gold for ₹{purchase.amount_inr}.",
        f"{lead}Done — {purchase.grams} g of gold (₹{purchase.amount_inr}) is now in your ledger.",
        f"{lead}Purchase confirmed: {purchase.grams} g for ₹{purchase.amount_inr}.",
    ])
    return _resp(reply, action="purchase_done", purchase=purchase.model_dump())


async def _handle_sip_create(
    parsed: ParsedIntent, user_id: str
) -> dict:
    if not parsed.amount or not parsed.frequency:
        missing = []
        if not parsed.amount:
            missing.append("an amount")
        if not parsed.frequency:
            missing.append("how often (daily, weekly, or monthly)")
        lead = _tone_lead(parsed.tone, "sip")
        return _resp(
            f"{lead}Just need {' and '.join(missing)} to set up your SIP — "
            f"for example, 'monthly SIP of ₹500'."
        )

    from app.clock import today
    start = parsed.start_date or today().isoformat()

    try:
        sip = await create_sip(
            user_id, parsed.amount, parsed.frequency, start, str(uuid.uuid4())
        )
    except SipError as exc:
        err = str(exc)
        lead = _tone_lead(parsed.tone, "error")
        if "past" in err:
            return _resp(
                f"{lead}That start date is in the past, so I can start it from today ({start}) instead. "
                f"Want to go with a {parsed.frequency} SIP of ₹{parsed.amount}?",
                action="show_sip_form",
            )
        return _resp(f"{lead}Couldn't create that SIP: {err}")

    lead = _tone_lead(parsed.tone, "sip")
    reply = random.choice([
        f"{lead}SIP is live — ₹{sip.amount_inr} {sip.frequency}, first instalment due {sip.next_due}.",
        f"{lead}All set! Your {sip.frequency} SIP of ₹{sip.amount_inr} starts {sip.next_due}.",
    ])
    return _resp(reply, action="sip_done", sip=sip.model_dump())


async def _handle_sip_manage(
    parsed: ParsedIntent, user_id: str, sip_id: Optional[int]
) -> dict:
    action = parsed.sip_action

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
                f"You have {len(eligible)} SIPs that can be {action}d — which one?\n"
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

        return _resp(
            f"Done — SIP #{updated.sip_id} (₹{updated.amount_inr} {updated.frequency}) "
            f"is now {updated.status}.",
            action="show_sip_list",
        )

    return _resp("Not sure what you'd like to change — I can pause, cancel, or list your SIPs.")


def _handle_gold_info(parsed: ParsedIntent) -> dict:
    price = GOLD_PRICE_PER_GRAM
    lead = _tone_lead(parsed.tone, "info")
    if parsed.amount:
        from app.money import calculate_quote, parse_amount
        try:
            amount = parse_amount(parsed.amount)
            q = calculate_quote(amount, price)
            return _resp(
                f"{lead}" + random.choice([
                    f"₹{q.amount_inr} gets you {q.grams} g of gold right now (₹{q.gold_value_inr} gold + ₹{q.gst_inr} GST at ₹{price}/g).",
                    f"At today's rate of ₹{price}/g, ₹{q.amount_inr} comes out to {q.grams} g — that's ₹{q.gold_value_inr} gold and ₹{q.gst_inr} GST.",
                ])
            )
        except GoldCalculationError as exc:
            return _resp(f"{_tone_lead(parsed.tone, 'error')}{exc}")
    return _resp(
        f"{lead}" + random.choice([
            f"Today's gold price is ₹{price}/g. You can buy anywhere from ₹10 to ₹50,000.",
            f"Gold is at ₹{price} per gram right now — purchases work from ₹10 up to ₹50,000.",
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
    """
    parsed = await detect_intent(message)
    record(user_id, "chat.intent", {
        "intent": parsed.intent,
        "source": parsed.source,
        "amount": parsed.amount,
        "tone": parsed.tone,
    })

    intent = parsed.intent

    if intent == "unsafe":
        result = _handle_unsafe()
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
        result = _handle_gold_info(parsed)
    elif intent in ("buy_gold", "buy_gold_no_amount"):
        result = await _handle_buy_gold(parsed, user_id)
    elif intent == "confirm_purchase":
        result = await _handle_confirm(parsed, user_id, quote_id)
    elif intent == "confirm_no_quote":
        result = _resp(
            "There's no active quote to confirm yet — "
            "tell me how much gold you'd like to buy and I'll get you one."
        )
    elif intent == "sip_create":
        result = await _handle_sip_create(parsed, user_id)
    elif intent == "sip_create_partial":
        result = await _handle_sip_create(parsed, user_id)
    elif intent == "sip_manage":
        result = await _handle_sip_manage(parsed, user_id, sip_id)
    else:
        result = _handle_unclear(parsed.tone)

    # Introduce Penny once on the first turn of a session for non-smalltalk, non-unsafe replies
    if is_first_message is True and intent not in ("smalltalk", "unsafe") and "penny" not in result["reply"].lower():
        result["reply"] = random.choice(_INTRO_PREFIXES) + result["reply"]

    result["intent"] = parsed.intent
    result["source"] = parsed.source
    return result
