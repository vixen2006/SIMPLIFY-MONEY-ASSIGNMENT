"""
Tests for chat memory, pending actions, and newest-first message priority.

Rules are forced (no LLM keys) so the fallback path is exercised end to end:
the fallback must follow the same priority rules as the LLM path.

Covered:
  - error followed by "try again" (pending kept, no re-asking details)
  - changing the amount ("buy for 10" -> "make it 20": new quote, old never confirmed)
  - changing the topic (question answered, purchase not forced)
  - cancelling ("cancel" / "no" / "rehne do") clears pending
  - "yes" with nothing pending asks a short question, never buys
  - "yes" sent twice buys once
  - two different users never share history or pending actions
  - history stored per user; last 5 exchanges; chronological order for the LLM
  - ambiguous "it" asks a question instead of guessing a purchase
  - SIP details gathered/changed across turns need confirmation
"""

import datetime
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport


# ---------------------------------------------------------------------------
# Fixture (same pattern as tests/test_chat.py)
# ---------------------------------------------------------------------------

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


async def chat(client, message, user_id="alice", quote_id=None, sip_id=None):
    return await client.post("/chat", json={
        "user_id": user_id,
        "message": message,
        "quote_id": quote_id,
        "sip_id": sip_id,
    })


async def ledger(client, user_id):
    return (await client.get("/ledger", params={"user_id": user_id})).json()


async def sips(client, user_id):
    return (await client.get("/sips", params={"user_id": user_id})).json()


# ---------------------------------------------------------------------------
# Changing the amount — newest message wins, new quote, old quote abandoned
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_changing_amount_makes_new_quote_and_never_confirms_old(client):
    r1 = await chat(client, "buy for 10")
    d1 = r1.json()
    assert d1["action"] == "show_quote"
    assert d1["quote"]["amount_inr"] == "10"
    old_quote_id = d1["quote"]["quote_id"]

    r2 = await chat(client, "make it 20")
    d2 = r2.json()
    assert d2["action"] == "show_quote"
    assert d2["quote"]["amount_inr"] == "20"
    new_quote_id = d2["quote"]["quote_id"]
    assert new_quote_id != old_quote_id

    # Nothing has been bought yet.
    assert (await ledger(client, "alice"))["entries"] == []

    # "yes" confirms ONLY the latest quote (20), never the old one (10).
    r3 = await chat(client, "yes")
    d3 = r3.json()
    assert d3["action"] == "purchase_done"
    assert d3["purchase"]["amount_inr"] == "20"
    assert d3["purchase"]["quote_id"] == new_quote_id

    entries = (await ledger(client, "alice"))["entries"]
    assert len(entries) == 1
    assert entries[0]["amount_inr"] == "20"


# ---------------------------------------------------------------------------
# Changing the topic — answer the new question, don't force the old purchase
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_changing_topic_answers_new_question_without_forcing_purchase(client):
    r1 = await chat(client, "buy for 10")
    quote_id = r1.json()["quote"]["quote_id"]

    r2 = await chat(client, "what was the price?")
    d2 = r2.json()
    assert d2["intent"] == "gold_info"
    assert d2["action"] == "none"
    assert d2["purchase"] is None
    assert d2["quote"] is None
    assert "12646" in d2["reply"] or "price" in d2["reply"].lower()
    assert "confirm" not in d2["reply"].lower()
    assert (await ledger(client, "alice"))["entries"] == []

    # Pending action survived the topic change; "yes" still confirms the 10 quote.
    r3 = await chat(client, "yes")
    d3 = r3.json()
    assert d3["action"] == "purchase_done"
    assert d3["purchase"]["quote_id"] == quote_id
    assert d3["purchase"]["amount_inr"] == "10"


# ---------------------------------------------------------------------------
# Cancelling — clears the pending action, later "yes" cannot buy
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_word", ["cancel", "no", "rehne do"])
async def test_cancel_clears_pending(client, cancel_word):
    import app.memory as mem

    user = "cancel_" + cancel_word.replace(" ", "_")
    r1 = await chat(client, "buy for 10", user_id=user)
    assert r1.json()["action"] == "show_quote"
    assert await mem.get_pending(user) is not None

    r2 = await chat(client, cancel_word, user_id=user)
    d2 = r2.json()
    assert d2["action"] == "none"
    assert d2["purchase"] is None
    assert d2["quote"] is None
    assert await mem.get_pending(user) is None

    r3 = await chat(client, "yes", user_id=user)
    d3 = r3.json()
    assert d3["action"] == "none"
    assert d3["purchase"] is None
    assert (await ledger(client, user))["entries"] == []


# ---------------------------------------------------------------------------
# "yes" with nothing pending
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_yes_with_nothing_pending_asks_question_and_never_buys(client):
    r = await chat(client, "yes", user_id="nobody")
    d = r.json()
    assert d["action"] == "none"
    assert d["purchase"] is None
    assert d["reply"].endswith("?")
    assert (await ledger(client, "nobody"))["entries"] == []


# ---------------------------------------------------------------------------
# "yes" sent twice — buys exactly once
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_yes_sent_twice_buys_only_once(client):
    import app.memory as mem

    r1 = await chat(client, "Buy gold worth 500", user_id="alice")
    assert r1.json()["action"] == "show_quote"

    r2 = await chat(client, "yes", user_id="alice")
    d2 = r2.json()
    assert d2["action"] == "purchase_done"
    assert d2["purchase"]["amount_inr"] == "500"
    assert await mem.get_pending("alice") is None

    r3 = await chat(client, "yes", user_id="alice")
    d3 = r3.json()
    assert d3["action"] == "none"
    assert d3["purchase"] is None

    entries = (await ledger(client, "alice"))["entries"]
    assert len(entries) == 1
    assert entries[0]["amount_inr"] == "500"


# ---------------------------------------------------------------------------
# Two different users never see each other's pending action or history
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_users_are_isolated(client):
    import app.memory as mem

    r = await chat(client, "buy for 10", user_id="alice")
    alice_quote_id = r.json()["quote"]["quote_id"]

    # Bob has nothing pending: "yes" cannot buy Alice's quote.
    bob_yes = await chat(client, "yes", user_id="bob")
    db_yes = bob_yes.json()
    assert db_yes["action"] == "none"
    assert db_yes["purchase"] is None
    assert (await ledger(client, "bob"))["entries"] == []

    # Bob cannot modify Alice's pending amount either.
    bob_mod = await chat(client, "make it 20", user_id="bob")
    assert bob_mod.json()["action"] == "none"
    assert bob_mod.json()["quote"] is None

    # Alice's pending action is untouched by anything Bob said.
    alice_pending = await mem.get_pending("alice")
    assert alice_pending is not None
    assert alice_pending["amount"] == "10"
    assert alice_pending["quote_id"] == alice_quote_id
    assert await mem.get_pending("bob") is None

    # Alice confirms her own 10 quote; Bob still has no purchases.
    alice_yes = await chat(client, "yes", user_id="alice")
    assert alice_yes.json()["purchase"]["amount_inr"] == "10"
    assert (await ledger(client, "bob"))["entries"] == []

    # Histories are separate too.
    alice_hist = await mem.get_history("alice", limit_exchanges=5)
    bob_hist = await mem.get_history("bob", limit_exchanges=5)
    assert any("buy for 10" in m["content"] for m in alice_hist)
    assert all("buy for 10" not in m["content"] for m in bob_hist)


# ---------------------------------------------------------------------------
# Errors keep the pending action; "try again" retries without re-asking
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_error_then_try_again_on_sip_keeps_pending_and_succeeds(client):
    import app.memory as mem

    # Full request still needs confirmation first. Nothing created.
    r1 = await chat(client, "Set up a monthly SIP of 500 starting 2020-01-01")
    d1 = r1.json()
    assert d1["action"] != "sip_done"
    assert d1["sip"] is None
    assert await sips(client, "alice") == []
    pending = await mem.get_pending("alice")
    assert pending["kind"] == "sip"
    assert pending["amount"] == "500"
    assert pending["frequency"] == "monthly"
    assert pending["status"] == "confirm"

    # "yes" attempts creation with the past start date -> SIP error. Nothing created.
    r2 = await chat(client, "yes")
    d2 = r2.json()
    assert d2["action"] != "sip_done"
    assert d2["sip"] is None
    assert await sips(client, "alice") == []

    pending = await mem.get_pending("alice")
    assert pending is not None
    assert pending["kind"] == "sip"
    assert pending["amount"] == "500"
    assert pending["frequency"] == "monthly"
    assert pending["status"] == "error"

    # "try again" asks for confirmation again (start falls back to today);
    # it must not create the SIP without "yes".
    r3 = await chat(client, "try again")
    d3 = r3.json()
    assert d3["action"] != "sip_done"
    assert d3["sip"] is None
    assert await sips(client, "alice") == []
    assert "confirm" in d3["reply"].lower()

    # "yes" now creates it with the stored details and today's start date.
    r4 = await chat(client, "yes")
    d4 = r4.json()
    assert d4["action"] == "sip_done"
    assert d4["sip"]["amount_inr"] == "500"
    assert d4["sip"]["frequency"] == "monthly"
    # The first instalment ran on creation (2024-01-15); next due is Feb 15.
    assert d4["sip"]["next_due"] == "2024-02-15"

    created = await sips(client, "alice")
    assert len(created) == 1
    assert created[0]["amount_inr"] == "500"
    assert await mem.get_pending("alice") is None


@pytest.mark.asyncio
async def test_buy_error_keeps_amount_for_retry_and_does_not_reask(client):
    import app.memory as mem

    r1 = await chat(client, "buy for 5")   # below ₹10 minimum
    d1 = r1.json()
    assert d1["action"] == "none"
    assert d1["purchase"] is None

    pending = await mem.get_pending("alice")
    assert pending is not None
    assert pending["kind"] == "buy"
    assert pending["amount"] == "5"
    assert pending["status"] == "error"

    # "try again" retries the saved amount — it must not ask for the amount again.
    r2 = await chat(client, "try again")
    d2 = r2.json()
    assert d2["action"] == "none"
    assert d2["purchase"] is None
    assert "how much" not in d2["reply"].lower()
    assert "try again" in d2["reply"].lower()

    pending_after = await mem.get_pending("alice")
    assert pending_after is not None
    assert pending_after["amount"] == "5"

    # User can still change the amount to a valid one and confirm.
    r3 = await chat(client, "make it 50")
    d3 = r3.json()
    assert d3["action"] == "show_quote"
    assert d3["quote"]["amount_inr"] == "50"

    r4 = await chat(client, "yes")
    assert r4.json()["action"] == "purchase_done"
    assert r4.json()["purchase"]["amount_inr"] == "50"


# ---------------------------------------------------------------------------
# Ambiguous "it" -> one short question, never guess a purchase
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ambiguous_it_asks_question_and_never_guesses_purchase(client):
    import app.memory as mem

    await chat(client, "buy for 10")
    r = await chat(client, "it")
    d = r.json()
    assert d["action"] == "none"
    assert d["purchase"] is None
    assert d["reply"].endswith("?")
    assert (await ledger(client, "alice"))["entries"] == []
    assert await mem.get_pending("alice") is not None


# ---------------------------------------------------------------------------
# SIP details gathered/changed across turns are confirmed before creation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_complete_sip_request_requires_yes_before_creation(client):
    import app.memory as mem

    r1 = await chat(client, "Set up a monthly SIP of 700 starting 2024-01-15")
    d1 = r1.json()
    assert d1["action"] != "sip_done"
    assert d1["sip"] is None
    assert "confirm" in d1["reply"].lower()
    assert await sips(client, "alice") == []

    pending = await mem.get_pending("alice")
    assert pending["kind"] == "sip"
    assert pending["status"] == "confirm"

    r2 = await chat(client, "yes")
    d2 = r2.json()
    assert d2["action"] == "sip_done"
    assert d2["sip"]["amount_inr"] == "700"
    assert d2["sip"]["frequency"] == "monthly"
    created = await sips(client, "alice")
    assert len(created) == 1
    assert created[0]["amount_inr"] == "700"


@pytest.mark.asyncio
async def test_sip_details_need_confirmation_and_change_updates_amount(client):
    import app.memory as mem

    r1 = await chat(client, "monthly SIP of 500")
    d1 = r1.json()
    assert d1["action"] == "none"
    assert "confirm" in d1["reply"].lower()
    assert await sips(client, "alice") == []

    pending = await mem.get_pending("alice")
    assert pending["kind"] == "sip"
    assert pending["amount"] == "500"
    assert pending["frequency"] == "monthly"

    r2 = await chat(client, "make it 1000")
    d2 = r2.json()
    assert d2["action"] == "none"
    assert "1000" in d2["reply"]
    assert await sips(client, "alice") == []

    r3 = await chat(client, "yes")
    d3 = r3.json()
    assert d3["action"] == "sip_done"
    assert d3["sip"]["amount_inr"] == "1000"
    assert d3["sip"]["frequency"] == "monthly"

    created = await sips(client, "alice")
    assert len(created) == 1
    assert created[0]["amount_inr"] == "1000"
    assert await mem.get_pending("alice") is None


# ---------------------------------------------------------------------------
# History storage, ordering, 5-exchange window, and LLM context
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_multi_sip_pause_by_number_and_explicit_id(client):
    async def make(user, amount, key):
        r = await client.post("/sips", json={
            "user_id": user, "amount_inr": amount, "frequency": "daily",
            "start_date": "2024-01-16", "sip_key": key,
        })
        assert r.status_code == 200
        return r.json()["sip_id"]

    id1 = await make("alice", "100", "k1")
    id2 = await make("alice", "200", "k2")
    id3 = await make("alice", "300", "k3")

    # Asking to pause lists all three numbered.
    r1 = await chat(client, "Pause my SIP")
    d1 = r1.json()
    assert d1["action"] == "show_sip_list"
    assert "which one" in d1["reply"].lower()
    assert f"1. SIP #{id1}" in d1["reply"]
    assert f"2. SIP #{id2}" in d1["reply"]
    assert f"3. SIP #{id3}" in d1["reply"]

    # Reply "2" pauses the second listed SIP only.
    r2 = await chat(client, "2")
    assert r2.json()["action"] == "show_sip_list"
    statuses = {s["sip_id"]: s["status"] for s in await sips(client, "alice")}
    assert statuses == {id1: "active", id2: "paused", id3: "active"}

    # Explicit "pause SIP #<id>" pauses exactly that one.
    r3 = await chat(client, f"pause SIP #{id3}")
    assert r3.json()["action"] == "show_sip_list"
    statuses = {s["sip_id"]: s["status"] for s in await sips(client, "alice")}
    assert statuses == {id1: "active", id2: "paused", id3: "paused"}

    # Cancel by numbered prompt works too.
    r4 = await chat(client, "cancel my SIP")
    assert "which one" in r4.json()["reply"].lower()
    r5 = await chat(client, "1")
    assert r5.json()["action"] == "show_sip_list"
    statuses = {s["sip_id"]: s["status"] for s in await sips(client, "alice")}
    assert statuses == {id1: "cancelled", id2: "paused", id3: "paused"}

    # Explicit cancel by id works.
    r6 = await chat(client, f"cancel SIP #{id2}")
    assert r6.json()["action"] == "show_sip_list"
    statuses = {s["sip_id"]: s["status"] for s in await sips(client, "alice")}
    assert statuses == {id1: "cancelled", id2: "cancelled", id3: "paused"}


@pytest.mark.asyncio
async def test_multi_sip_selection_enforces_ownership(client):
    r = await client.post("/sips", json={
        "user_id": "alice", "amount_inr": "100", "frequency": "daily",
        "start_date": "2024-01-16", "sip_key": "alice-key",
    })
    alice_id = r.json()["sip_id"]

    # Bob cannot pause/cancel Alice's SIP by explicit id.
    r1 = await chat(client, f"pause SIP #{alice_id}", user_id="bob")
    assert r1.json()["action"] != "show_sip_list"
    assert "could not" in r1.json()["reply"].lower()
    r2 = await chat(client, f"cancel SIP #{alice_id}", user_id="bob")
    assert "could not" in r2.json()["reply"].lower()

    alice_sips = await sips(client, "alice")
    assert len(alice_sips) == 1
    assert alice_sips[0]["status"] == "active"

    # Bob sees no eligible SIPs of his own, even though Alice has one.
    r3 = await chat(client, "pause my SIP", user_id="bob")
    assert "no sips" in r3.json()["reply"].lower()
    alice_sips = await sips(client, "alice")
    assert alice_sips[0]["status"] == "active"


@pytest.mark.asyncio
async def test_history_is_per_user_chronological_and_limited_to_last_5_exchanges(client):
    import app.memory as mem

    for i in range(1, 8):
        await mem.add_message("hist_user", "user", f"u{i}")
        await mem.add_message("hist_user", "assistant", f"a{i}")

    hist = await mem.get_history("hist_user", limit_exchanges=5)
    # Last 5 exchanges = 10 messages, oldest first (normal chronological order).
    assert [m["content"] for m in hist] == [
        "u3", "a3", "u4", "a4", "u5", "a5", "u6", "a6", "u7", "a7",
    ]
    assert hist[0]["role"] == "user"
    assert hist[-1]["role"] == "assistant"

    # Another user sees none of it.
    assert await mem.get_history("other_user", limit_exchanges=5) == []


@pytest.mark.asyncio
async def test_chat_passes_last_exchanges_and_pending_to_intent_context(client, monkeypatch):
    import app.chat as chat_mod
    import app.intent as intent_mod

    captured = {}
    real_detect = chat_mod.detect_intent

    async def spy(message):
        ctx = intent_mod._current_context()
        captured["history"] = list(ctx.get("history") or [])
        captured["pending"] = ctx.get("pending")
        return await real_detect(message)

    monkeypatch.setattr(chat_mod, "detect_intent", spy)

    await chat(client, "buy for 10", user_id="ctx_user")
    await chat(client, "make it 20", user_id="ctx_user")

    history = captured["history"]
    assert len(history) == 2  # one exchange so far (user + assistant)
    assert history[0] == {"role": "user", "content": "buy for 10"}
    assert history[1]["role"] == "assistant"
    assert "₹10" in history[1]["content"]

    pending = captured["pending"]
    assert pending["kind"] == "buy"
    assert pending["amount"] == "10"
    assert pending["quote_id"] is not None


def test_llm_messages_use_chronological_history_with_priority_instructions():
    import app.intent as intent_mod

    history = [
        {"role": "user", "content": "buy for 10"},
        {"role": "assistant", "content": "Here's your quote for ₹10..."},
        {"role": "user", "content": "make it 20"},
        {"role": "assistant", "content": "Here's your quote for ₹20..."},
    ]
    pending = {"kind": "buy", "amount": "20", "quote_id": 2, "status": "quoted"}

    messages = intent_mod._groq_messages("yes", history, pending)

    system = messages[0]
    assert system["role"] == "system"
    low = system["content"].lower()
    assert "chronological" in low
    assert "override" in low
    assert "pending action" in low

    # History stays in normal chronological order (oldest first), newest last.
    middle = messages[1:-1]
    assert [m["content"] for m in middle] == [
        "buy for 10",
        "Here's your quote for ₹10...",
        "make it 20",
        "Here's your quote for ₹20...",
    ]
    assert [m["role"] for m in middle] == ["user", "assistant", "user", "assistant"]

    # Current message is last.
    assert messages[-1] == {"role": "user", "content": "yes"}
