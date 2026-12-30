"""
Tests for the help + explain intents (with and without the LLM).

Covers:
  - help questions (English, Hinglish, typos) classify as `help`
  - explain questions for sip, digital_gold, 24k, gst, grams, quotes,
    pause, cancel, pause_cancel and sell classify as `explain` with the topic
  - normal commands (buy, SIP create/manage, confirm, cancel, listing) still work
  - help/explain replies are written in code, are read-only, never create a
    quote/SIP/purchase, and never erase or overwrite a pending action
  - questions are guarded even when the LLM would return an action intent
  - the LLM path supports help/explain and validates/normalizes topics
"""

import datetime

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    import importlib
    import app.db as db;         importlib.reload(db)
    import app.events as ev;     importlib.reload(ev)
    import app.clock as clk;     importlib.reload(clk)
    import app.memory as mem;    importlib.reload(mem)
    import app.intent as intent; importlib.reload(intent)
    import app.sips as sips;     importlib.reload(sips)
    import app.purchases as pur; importlib.reload(pur)
    import app.chat as chat;     importlib.reload(chat)
    import app.main as main;     importlib.reload(main)

    clk.set_fake_today(datetime.date(2024, 1, 15))
    await db.create_tables()

    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://test"
    ) as ac:
        yield ac


async def chat(client, message, user_id="alice", **extra):
    return await client.post("/chat", json={
        "user_id": user_id,
        "message": message,
        "quote_id": None,
        "sip_id": None,
        **extra,
    })


async def history(client, user_id):
    return (await client.get("/chat/history", params={"user_id": user_id})).json()


async def ledger(client, user_id):
    return (await client.get("/ledger", params={"user_id": user_id})).json()


async def sips(client, user_id):
    return (await client.get("/sips", params={"user_id": user_id})).json()


# ---------------------------------------------------------------------------
# Rule-based classification (no LLM keys)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("msg", [
    "what can you do?",
    "what all can you do",
    "can u tell me what all can u do",
    "help",
    "help me",
    "i need some help",
    "what can penny help with",
    "what do you offer",
    "how can you help me?",
    "kya kya kar sakte ho",
    "aap kya kar sakte ho",
])
async def test_rules_help_phrasings(client, msg):
    import app.intent as intent
    p = await intent.detect_intent(msg)
    assert p.intent == "help"
    assert p.source == "rules"
    assert p.topic is None


@pytest.mark.asyncio
@pytest.mark.parametrize("msg,topic", [
    # SIP — English, Hinglish and typos
    ("what is sip", "sip"),
    ("what is SIP?", "sip"),
    ("wat is sip", "sip"),
    ("wht is sipp", "sip"),
    ("sip kya hota hai", "sip"),
    ("sip hota hai", "sip"),
    ("sip ka matlab kya hai", "sip"),
    ("how does a SIP work?", "sip"),
    ("explain SIP", "sip"),
    # digital gold
    ("what is digital gold?", "digital_gold"),
    ("digital gold kya hai", "digital_gold"),
    ("digi gold kya hota hai", "digital_gold"),
    # 24K
    ("what is 24K?", "24k"),
    ("what does 99.9% mean?", "24k"),
    ("24k kya hota hai", "24k"),
    ("what is the purity of gold here?", "24k"),
    # GST
    ("what is GST on gold?", "gst"),
    ("gst kya hai", "gst"),
    ("gold me gst kitna hai", "gst"),
    # grams
    ("what are grams?", "grams"),
    ("gram kya hai", "grams"),
    # quotes
    ("what is a quote?", "quotes"),
    ("qoute kya hai", "quotes"),
    ("how do quotes work?", "quotes"),
    # pause / cancel
    ("how to pause my sip", "pause"),
    ("can i pause my sip?", "pause"),
    ("how to cancel my sip", "cancel"),
    ("can i cancel my sip?", "cancel"),
    ("how to pause or cancel a sip", "pause_cancel"),
    # selling (not supported)
    ("how to sell gold?", "sell"),
    ("can i sell my gold", "sell"),
    ("sell kya hota hai", "sell"),
    ("kya aap gold bechte ho", "sell"),
    ("gold kaise bechna hai", "sell"),
])
async def test_rules_explain_phrasings(client, msg, topic):
    import app.intent as intent
    p = await intent.detect_intent(msg)
    assert p.intent == "explain"
    assert p.topic == topic
    assert p.source == "rules"


@pytest.mark.asyncio
@pytest.mark.parametrize("msg,intent,amount,frequency,sip_action", [
    ("buy gold for 500", "buy_gold", "500", None, None),
    ("Buy gold worth 500 rupees", "buy_gold", "500", None, None),
    ("Set up a monthly SIP of 500", "sip_create", "500", "monthly", None),
    ("I want a SIP", "sip_create_partial", None, None, None),
    ("pause my SIP", "sip_manage", None, None, "pause"),
    ("show my sips", "sip_manage", None, None, "list"),
    ("what are my sips?", "sip_manage", None, None, "list"),
    ("cancel", "cancel_pending", None, None, None),
    ("yes", "confirm_purchase", None, None, None),
    ("how much gold can I buy for 500 rupees?", "gold_info", "500", None, None),
    ("What is the gold price today?", "gold_info", None, None, None),
    ("Should I buy gold?", "investment_advice", None, None, None),
    ("what's the last date for ITR filing?", "itr_query", None, None, None),
    ("hi", "smalltalk", None, None, None),
    ("Book me a cab", "unrelated", None, None, None),
])
async def test_normal_commands_still_route_correctly(
    client, msg, intent, amount, frequency, sip_action
):
    import app.intent as intent_mod
    p = await intent_mod.detect_intent(msg)
    assert p.intent == intent
    assert p.amount == amount
    assert p.frequency == frequency
    assert p.sip_action == sip_action


# ---------------------------------------------------------------------------
# Chat responses: code-authored, read-only, accurate for this app
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_help_reply_lists_real_capabilities(client):
    r = await chat(client, "what can you do?", user_id="help_u")
    assert r.status_code == 200
    d = r.json()
    assert d["intent"] == "help"
    assert d["action"] == "none"
    assert d["quote"] is None and d["purchase"] is None and d["sip"] is None
    low = d["reply"].lower()
    for word in ("gold", "price", "quote", "sip", "ledger", "sell"):
        assert word in low
    assert "simulated" in low
    assert (await ledger(client, "help_u"))["entries"] == []
    assert await sips(client, "help_u") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("msg,expected_intent,required_words", [
    ("sip kya hota hai", "explain", ["sip", "recurring", "confirm", "daily", "weekly", "monthly"]),
    ("wat is sip", "explain", ["sip", "recurring", "confirm"]),
    ("what is digital gold?", "explain", ["digital gold", "24k (99.9%)", "simulated", "ledger"]),
    ("what is 24K?", "explain", ["24k (99.9%)", "99.9%", "22k"]),
    ("what is GST on gold?", "explain", ["3%", "gst", "gold value"]),
    ("what are grams?", "explain", ["grams", "4 decimal", "gold value", "price per gram"]),
    ("what is a quote?", "explain", ["quote", "gst", "grams", "confirm"]),
    ("how to pause my sip", "explain", ["pause", "no resume", "cancel"]),
    ("how to cancel my sip", "explain", ["cancel", "permanent", "cancel sip #1"]),
    ("how to pause or cancel a sip", "explain", ["pause", "cancel", "permanent"]),
    ("how to sell gold?", "explain", ["not supported", "24k (99.9%)", "sip"]),
])
async def test_explain_replies_are_code_written_and_accurate(
    client, msg, expected_intent, required_words
):
    user = "explain_" + str(abs(hash(msg)) % 100000)
    r = await chat(client, msg, user_id=user)
    assert r.status_code == 200
    d = r.json()
    assert d["intent"] == expected_intent
    assert d["action"] == "none"
    assert d["quote"] is None and d["purchase"] is None and d["sip"] is None
    low = d["reply"].lower()
    for word in required_words:
        assert word in low, f"{word!r} missing from {d['reply']!r}"
    # Nothing was bought or set up by asking a question.
    assert (await ledger(client, user))["entries"] == []
    assert await sips(client, user) == []
    assert (await history(client, user))["pending"] is None


# ---------------------------------------------------------------------------
# Questions never create anything or touch a pending action
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_help_and_explain_never_erase_pending_buy_and_yes_still_works(client):
    user = "pending_buy"
    r = await chat(client, "buy gold for 500", user_id=user)
    d = r.json()
    assert d["action"] == "show_quote"
    pending0 = (await history(client, user))["pending"]
    assert pending0["kind"] == "buy"
    assert pending0["amount"] == "500"
    assert pending0["quote_id"] == d["quote"]["quote_id"]

    for msg, expected in [
        ("what can you do?", "help"),
        ("wat is sip", "explain"),
        ("sip kya hota hai", "explain"),
        ("how to sell gold?", "explain"),
        ("how to pause my sip", "explain"),
        ("what is a quote?", "explain"),
    ]:
        r = await chat(client, msg, user_id=user)
        assert r.status_code == 200
        d = r.json()
        assert d["intent"] == expected
        assert d["action"] == "none"
        assert d["quote"] is None and d["purchase"] is None and d["sip"] is None

        pending = (await history(client, user))["pending"]
        assert pending is not None
        assert pending["kind"] == "buy"
        assert pending["amount"] == "500"
        assert pending["quote_id"] == pending0["quote_id"]
        assert pending["status"] == "quoted"
        assert (await ledger(client, user))["entries"] == []
        assert await sips(client, user) == []

    # The pending quote is still confirmable after the questions.
    r = await chat(client, "yes", user_id=user)
    d = r.json()
    assert d["action"] == "purchase_done"
    assert d["purchase"]["quote_id"] == pending0["quote_id"]
    assert d["purchase"]["amount_inr"] == "500"
    entries = (await ledger(client, user))["entries"]
    assert len(entries) == 1


@pytest.mark.asyncio
async def test_question_does_not_create_quote_or_sip(client):
    user = "no_side_effects"
    for msg in [
        "what is sip?",
        "wat is sip",
        "sip kya hota hai",
        "how to pause my sip",
        "how to cancel my sip",
        "how to sell gold",
        "what is gst on gold",
        "buy gold for 500?",
        "can you buy gold for 500?",
    ]:
        r = await chat(client, msg, user_id=user)
        assert r.status_code == 200
        d = r.json()
        assert d["action"] == "none"
        assert d["quote"] is None and d["purchase"] is None and d["sip"] is None
        assert (await history(client, user))["pending"] is None
        assert (await ledger(client, user))["entries"] == []
        assert await sips(client, user) == []


@pytest.mark.asyncio
async def test_explain_keeps_pending_sip_setup_usable(client):
    user = "pending_sip"
    r = await chat(client, "I want a SIP", user_id=user)
    assert r.json()["action"] == "none"
    pending0 = (await history(client, user))["pending"]
    assert pending0["kind"] == "sip"
    assert pending0["status"] == "collecting"

    r = await chat(client, "what is sip?", user_id=user)
    d = r.json()
    assert d["intent"] == "explain"
    assert d["action"] == "none"
    pending = (await history(client, user))["pending"]
    assert pending["kind"] == "sip"
    assert pending["status"] == "collecting"

    # Continue the original setup: still needs explicit confirmation.
    r = await chat(client, "monthly SIP of 500", user_id=user)
    d = r.json()
    assert d["action"] != "sip_done"
    assert "confirm" in d["reply"].lower()
    assert await sips(client, user) == []

    r = await chat(client, "yes", user_id=user)
    d = r.json()
    assert d["action"] == "sip_done"
    assert d["sip"]["amount_inr"] == "500"
    assert d["sip"]["frequency"] == "monthly"
    assert len(await sips(client, user)) == 1


@pytest.mark.asyncio
async def test_truly_unclear_asks_one_short_question(client):
    r = await chat(client, "blorptastic zzz", user_id="unclear_u")
    d = r.json()
    assert d["intent"] == "unclear"
    assert d["action"] == "none"
    assert d["reply"].count("?") == 1
    assert "didn't quite catch" in d["reply"].lower()
    assert (await history(client, "unclear_u"))["pending"] is None


# ---------------------------------------------------------------------------
# LLM path
# ---------------------------------------------------------------------------

def test_parse_llm_json_supports_help_and_explain_topics():
    import app.intent as intent

    h = intent._parse_llm_json({"intent": "help", "language": "hinglish"})
    assert h is not None and h.intent == "help" and h.topic is None

    e = intent._parse_llm_json({"intent": "explain", "topic": "digital-gold"})
    assert e is not None and e.intent == "explain" and e.topic == "digital_gold"

    e2 = intent._parse_llm_json({"intent": "explain", "explain_topic": "selling"})
    assert e2 is not None and e2.topic == "sell"

    # Invalid topics are discarded; non-explain intents never carry a topic.
    bad = intent._parse_llm_json({"intent": "explain", "topic": "astrology"})
    assert bad is not None and bad.topic is None
    other = intent._parse_llm_json({"intent": "gold_info", "topic": "sip"})
    assert other is not None and other.topic is None


@pytest.mark.asyncio
async def test_llm_path_returns_help_and_explain(client, monkeypatch):
    import app.intent as intent_mod

    monkeypatch.setenv("GROQ_API_KEY", "test-fake-key-do-not-use")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    calls = []

    async def _fake_groq(message):
        calls.append(message)
        if "abilities" in message:
            return intent_mod.ParsedIntent(intent="help", source="llm")
        if "recurring gold plan" in message:
            return intent_mod.ParsedIntent(
                intent="explain", topic="sip", source="llm"
            )
        return None

    monkeypatch.setattr(intent_mod, "_call_groq", _fake_groq)

    # These phrasings are not caught by the deterministic fast path,
    # so the LLM classification is used and its source is preserved.
    p_help = await intent_mod.detect_intent("tell me your abilities")
    assert p_help.intent == "help" and p_help.source == "llm"

    p_exp = await intent_mod.detect_intent("recurring gold plan?")
    assert p_exp.intent == "explain" and p_exp.topic == "sip" and p_exp.source == "llm"
    assert len(calls) == 2

    # End to end through /chat: replies still come from code and do not mutate.
    user = "llm_user"
    for msg, expected_intent, expected_source, word in [
        ("tell me your abilities", "help", "llm", "sip"),
        ("recurring gold plan?", "explain", "llm", "confirm"),
    ]:
        r = await chat(client, msg, user_id=user)
        assert r.status_code == 200
        d = r.json()
        assert d["intent"] == expected_intent
        assert d["source"] == expected_source
        assert d["action"] == "none"
        assert d["quote"] is None and d["purchase"] is None and d["sip"] is None
        assert word in d["reply"].lower()

    assert (await history(client, user))["pending"] is None
    assert (await ledger(client, user))["entries"] == []
    assert await sips(client, user) == []


@pytest.mark.asyncio
async def test_llm_mislabelled_question_cannot_trigger_action(client, monkeypatch):
    import app.intent as intent_mod

    monkeypatch.setenv("GROQ_API_KEY", "test-fake-key-do-not-use")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    async def _fake_groq(message):
        # Simulate a bad LLM: labels a question as a purchase / SIP creation.
        if "sip" in message.lower():
            return intent_mod.ParsedIntent(
                intent="sip_create", amount="500", frequency="monthly", source="llm"
            )
        return intent_mod.ParsedIntent(intent="buy_gold", amount="500", source="llm")

    monkeypatch.setattr(intent_mod, "_call_groq", _fake_groq)

    user = "llm_guard"
    for msg in ["can you buy gold for 500?", "could you set up a sip of 500?"]:
        p = await intent_mod.detect_intent(msg)
        assert p.intent not in (
            "buy_gold", "buy_gold_no_amount", "sip_create",
            "sip_create_partial", "confirm_purchase", "cancel_pending",
        )

        r = await chat(client, msg, user_id=user)
        d = r.json()
        assert d["action"] == "none"
        assert d["quote"] is None and d["purchase"] is None and d["sip"] is None
        assert (await history(client, user))["pending"] is None
        assert (await ledger(client, user))["entries"] == []
        assert await sips(client, user) == []


# ---------------------------------------------------------------------------
# UI: intent/source labels stay in the API/logs, not in chat bubbles
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_chat_ui_does_not_render_intent_source_labels(client):
    js = await client.get("/static/app.js")
    assert js.status_code == 200
    assert "msg-meta" not in js.text

    css = await client.get("/static/style.css")
    assert css.status_code == 200
    assert "msg-meta" not in css.text

    # Backend still returns intent/source for logs/debugging.
    r = await chat(client, "hi", user_id="ui_label_user")
    d = r.json()
    assert d["intent"] == "smalltalk"
    assert d["source"] == "rules"
