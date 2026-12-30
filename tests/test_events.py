"""
Tests for the durable event log (app/events.py) and show_journey.py.

Groups
------
1. events.record  — entries are written, fields are correct, keys never appear
2. Journey content — the right events appear for quotes, purchases, failures,
                     retries, and wrong-user rejections
3. show_journey   — script filters by user_id and formats output correctly
4. Resilience     — a bad log line does not crash show_journey
"""

import datetime
import json
import uuid as _uuid
import pytest
import pytest_asyncio
from pathlib import Path
from httpx import AsyncClient, ASGITransport


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    """Fresh DB and fresh event log per test."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "events.jsonl"))

    import importlib
    import app.db as db_mod;       importlib.reload(db_mod)
    import app.events as ev_mod;   importlib.reload(ev_mod)
    import app.clock as clk_mod;   importlib.reload(clk_mod)
    import app.sips as sips_mod;   importlib.reload(sips_mod)
    import app.purchases as pur;   importlib.reload(pur)
    import app.main as main_mod;   importlib.reload(main_mod)

    await db_mod.create_tables()
    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app), base_url="http://test"
    ) as ac:
        yield ac


@pytest.fixture
def log_path(tmp_path, monkeypatch):
    """Fixture that just sets up a temp log path and returns it."""
    p = tmp_path / "events.jsonl"
    monkeypatch.setenv("LOG_PATH", str(p))
    import importlib
    import app.events as ev_mod
    importlib.reload(ev_mod)
    return p


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def uid() -> str:
    return str(_uuid.uuid4())


def read_events(tmp_path) -> list[dict]:
    p = tmp_path / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


async def do_quote(client, user_id="alice", amount="500", quote_key=None):
    return await client.post("/quotes", json={
        "user_id": user_id, "amount_inr": amount,
        "quote_key": quote_key or uid(),
    })


async def do_purchase(client, user_id, quote_id, purchase_key=None):
    return await client.post("/purchases", json={
        "user_id": user_id, "quote_id": quote_id,
        "purchase_key": purchase_key or uid(),
    })


# ---------------------------------------------------------------------------
# 1. events.record basics
# ---------------------------------------------------------------------------

def test_record_writes_valid_json(tmp_path, log_path):
    import app.events as ev
    ev.record("alice", "test.event", {"foo": "bar"})
    events = read_events(tmp_path)
    assert len(events) == 1
    e = events[0]
    assert e["user_id"] == "alice"
    assert e["event"] == "test.event"
    assert e["data"]["foo"] == "bar"
    assert "ts" in e


def test_record_multiple_appends(tmp_path, log_path):
    import app.events as ev
    ev.record("alice", "a", {})
    ev.record("bob",   "b", {})
    ev.record("alice", "c", {})
    events = read_events(tmp_path)
    assert len(events) == 3
    assert events[0]["user_id"] == "alice"
    assert events[1]["user_id"] == "bob"
    assert events[2]["user_id"] == "alice"


def test_record_ts_is_utc_iso8601(tmp_path, log_path):
    import app.events as ev
    ev.record("alice", "test.ts", {})
    e = read_events(tmp_path)[0]
    # Must end with Z and contain T
    assert e["ts"].endswith("Z")
    assert "T" in e["ts"]


# ---------------------------------------------------------------------------
# 2. Journey content — correct events for each action
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_quote_created_event(client, tmp_path):
    await do_quote(client, user_id="alice", amount="500")
    events = read_events(tmp_path)
    created = [e for e in events if e["event"] == "quote.created"]
    assert len(created) == 1
    assert created[0]["user_id"] == "alice"
    assert created[0]["data"]["amount"] == "500"
    assert "grams" in created[0]["data"]
    assert "quote_id" in created[0]["data"]


@pytest.mark.asyncio
async def test_quote_rejected_event_on_bad_amount(client, tmp_path):
    await do_quote(client, user_id="alice", amount="-100")
    events = read_events(tmp_path)
    rejected = [e for e in events if e["event"] == "quote.rejected"]
    assert len(rejected) == 1
    assert rejected[0]["user_id"] == "alice"
    assert "reason" in rejected[0]["data"]


@pytest.mark.asyncio
async def test_quote_duplicate_event_on_retry(client, tmp_path):
    key = uid()
    await do_quote(client, amount="500", quote_key=key)
    await do_quote(client, amount="500", quote_key=key)
    events = read_events(tmp_path)
    dupes = [e for e in events if e["event"] == "quote.duplicate"]
    assert len(dupes) == 1


@pytest.mark.asyncio
async def test_purchase_confirmed_event(client, tmp_path):
    qr = (await do_quote(client, user_id="alice", amount="1000")).json()
    await do_purchase(client, "alice", qr["quote_id"])
    events = read_events(tmp_path)
    confirmed = [e for e in events if e["event"] == "purchase.confirmed"]
    assert len(confirmed) == 1
    d = confirmed[0]["data"]
    assert d["amount"] == "1000"
    assert "grams" in d
    assert "purchase_id" in d


@pytest.mark.asyncio
async def test_purchase_rejected_event_on_double_confirm(client, tmp_path):
    qr = (await do_quote(client, user_id="alice", amount="500")).json()
    await do_purchase(client, "alice", qr["quote_id"])
    await do_purchase(client, "alice", qr["quote_id"])   # second attempt, new key
    events = read_events(tmp_path)
    rejected = [e for e in events if e["event"] == "purchase.rejected"]
    assert len(rejected) == 1
    assert "already been used" in rejected[0]["data"]["reason"]


@pytest.mark.asyncio
async def test_purchase_rejected_event_on_wrong_user(client, tmp_path):
    qr = (await do_quote(client, user_id="alice", amount="500")).json()
    await do_purchase(client, "bob", qr["quote_id"])     # wrong user
    events = read_events(tmp_path)
    rejected = [e for e in events if e["event"] == "purchase.rejected"]
    assert len(rejected) == 1
    assert rejected[0]["user_id"] == "bob"


@pytest.mark.asyncio
async def test_purchase_duplicate_event_on_retry(client, tmp_path):
    qr = (await do_quote(client, user_id="alice", amount="500")).json()
    pkey = uid()
    await do_purchase(client, "alice", qr["quote_id"], purchase_key=pkey)
    await do_purchase(client, "alice", qr["quote_id"], purchase_key=pkey)
    events = read_events(tmp_path)
    dupes = [e for e in events if e["event"] == "purchase.duplicate"]
    assert len(dupes) == 1


@pytest.mark.asyncio
async def test_no_key_values_in_log(client, tmp_path):
    """quote_key and purchase_key must never appear as event data values."""
    quote_key = uid()
    purchase_key = uid()
    qr = (await do_quote(client, user_id="alice", amount="500", quote_key=quote_key)).json()
    await do_purchase(client, "alice", qr["quote_id"], purchase_key=purchase_key)

    raw = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    assert quote_key not in raw,    "quote_key must not appear in event log"
    assert purchase_key not in raw, "purchase_key must not appear in event log"


@pytest.mark.asyncio
async def test_full_journey_event_order(client, tmp_path):
    """
    A quote then a purchase produces events in this order:
    quote.created → purchase.confirmed
    """
    qr = (await do_quote(client, user_id="alice", amount="500")).json()
    await do_purchase(client, "alice", qr["quote_id"])

    alice_events = [
        e for e in read_events(tmp_path) if e["user_id"] == "alice"
        and e["event"] in ("quote.created", "purchase.confirmed")
    ]
    assert [e["event"] for e in alice_events] == ["quote.created", "purchase.confirmed"]


# ---------------------------------------------------------------------------
# 3. show_journey filters and formats correctly
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_show_journey_filters_by_user(client, tmp_path, capsys):
    qr = (await do_quote(client, user_id="alice", amount="500")).json()
    await do_purchase(client, "alice", qr["quote_id"])
    await do_quote(client, user_id="bob", amount="1000")

    import importlib
    import show_journey as sj
    importlib.reload(sj)
    sj.show_journey("alice", str(tmp_path / "events.jsonl"))

    out = capsys.readouterr().out
    assert "alice" in out
    assert "bob" not in out
    assert "quote.created" in out
    assert "purchase.confirmed" in out


@pytest.mark.asyncio
async def test_show_journey_missing_file(tmp_path, capsys):
    import importlib
    import show_journey as sj
    importlib.reload(sj)
    with pytest.raises(SystemExit):
        sj.show_journey("alice", str(tmp_path / "no_such_file.jsonl"))


# ---------------------------------------------------------------------------
# 4. Resilience — bad log lines do not crash show_journey
# ---------------------------------------------------------------------------

def test_show_journey_skips_malformed_lines(tmp_path, capsys):
    log = tmp_path / "events.jsonl"
    log.write_text(
        '{"ts":"2024-01-01T00:00:00.000Z","user_id":"alice","event":"quote.created","data":{}}\n'
        'NOT VALID JSON\n'
        '{"ts":"2024-01-01T00:00:01.000Z","user_id":"alice","event":"purchase.confirmed","data":{}}\n',
        encoding="utf-8",
    )
    import importlib
    import show_journey as sj
    importlib.reload(sj)
    sj.show_journey("alice", str(log))   # must not raise
    out = capsys.readouterr().out
    assert "quote.created" in out
    assert "purchase.confirmed" in out


# ---------------------------------------------------------------------------
# 5. SIP journey events and cancelled SIPs
# ---------------------------------------------------------------------------

async def make_sip(client, user_id="alice", amount="500", frequency="daily",
                   start="2024-01-16", sip_key=None):
    return await client.post("/sips", json={
        "user_id": user_id, "amount_inr": amount,
        "frequency": frequency, "start_date": start,
        "sip_key": sip_key or uid(),
    })


@pytest.mark.asyncio
async def test_sip_lifecycle_events_in_journey_log(client, tmp_path):
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 15))
    key = uid()

    r = await make_sip(client, sip_key=key)
    assert r.status_code == 200
    sip_id = r.json()["sip_id"]

    # Same key again -> duplicate event.
    await make_sip(client, sip_key=key)
    # Pause then cancel.
    await client.post(f"/sips/{sip_id}/pause", params={"user_id": "alice"})
    await client.post(f"/sips/{sip_id}/cancel", params={"user_id": "alice"})

    events = read_events(tmp_path)
    sip_events = [e for e in events if e["event"].startswith("sip.")]
    assert [e["event"] for e in sip_events] == [
        "sip.created", "sip.duplicate", "sip.paused", "sip.cancelled",
    ]
    assert all(e["user_id"] == "alice" for e in sip_events)
    created = sip_events[0]["data"]
    assert created["sip_id"] == sip_id
    assert created["frequency"] == "daily"
    assert created["start_date"] == "2024-01-16"
    assert sip_events[1]["data"]["sip_id"] == sip_id
    assert sip_events[2]["data"]["sip_id"] == sip_id
    assert sip_events[3]["data"]["sip_id"] == sip_id

    # sip_key is never written to the log.
    raw = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    assert key not in raw

    # Journey view shows the SIP lifecycle for the right user.
    import importlib
    import show_journey as sj
    importlib.reload(sj)
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        sj.show_journey("alice", str(tmp_path / "events.jsonl"))
    out = buf.getvalue()
    for name in ("sip.created", "sip.duplicate", "sip.paused", "sip.cancelled"):
        assert name in out


@pytest.mark.asyncio
async def test_sip_instalment_events_in_journey_log(client, tmp_path, monkeypatch):
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 15))

    r = await make_sip(client, start="2024-01-16")
    sip_id = r.json()["sip_id"]

    # Advance to Jan 16: instalment completes.
    adv = await client.post("/demo/advance-day")
    assert adv.status_code == 200
    run1 = {i["due_date"]: i["status"] for i in adv.json()["instalments_run"]}
    assert run1 == {"2024-01-16": "completed"}

    # Advance to Jan 17 with the price source down: instalment pends.
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    adv2 = await client.post("/demo/advance-day")
    run2 = {i["due_date"]: i["status"] for i in adv2.json()["instalments_run"]}
    assert run2 == {"2024-01-17": "pending"}
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")

    events = read_events(tmp_path)
    sip_events = [
        e for e in events
        if e["event"].startswith("sip.") or e["event"].startswith("sip.instalment.")
    ]
    assert [e["event"] for e in sip_events] == [
        "sip.created",
        "sip.instalment.completed",
        "sip.instalment.pending",
    ]
    completed = sip_events[1]["data"]
    assert completed["sip_id"] == sip_id
    assert completed["due_date"] == "2024-01-16"
    assert completed["amount"] == "500"
    assert "grams" in completed
    pending = sip_events[2]["data"]
    assert pending["sip_id"] == sip_id
    assert pending["due_date"] == "2024-01-17"
    assert "reason" in pending


@pytest.mark.asyncio
async def test_cancelled_sip_is_not_charged_and_logged(client, tmp_path):
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 15))

    r = await make_sip(client, start="2024-01-16")
    sip_id = r.json()["sip_id"]
    cancel = await client.post(f"/sips/{sip_id}/cancel", params={"user_id": "alice"})
    assert cancel.json()["status"] == "cancelled"

    # Advance several days past the cancelled SIP's due dates.
    for _ in range(3):
        adv = await client.post("/demo/advance-day")
        assert adv.status_code == 200
        assert adv.json()["instalments_run"] == []

    sips = (await client.get("/sips", params={"user_id": "alice"})).json()
    assert sips[0]["status"] == "cancelled"
    assert sips[0]["next_due"] == "2024-01-16"   # never ran or advanced

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert ledger["entries"] == []
    assert ledger["total_amount_inr"] == "0"

    events = read_events(tmp_path)
    names = [
        e["event"] for e in events
        if e["user_id"] == "alice" and e["event"].startswith("sip.")
    ]
    assert names == ["sip.created", "sip.cancelled"]
    assert not any(n.startswith("sip.instalment.") for n in names)


@pytest.mark.asyncio
async def test_paused_sip_is_not_charged_until_resumed_never(client, tmp_path):
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 15))

    r = await make_sip(client, start="2024-01-16")
    sip_id = r.json()["sip_id"]
    await client.post(f"/sips/{sip_id}/pause", params={"user_id": "alice"})

    adv = await client.post("/demo/advance-day")
    assert adv.json()["instalments_run"] == []
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert ledger["entries"] == []

    events = read_events(tmp_path)
    names = [
        e["event"] for e in events
        if e["user_id"] == "alice" and e["event"].startswith("sip.")
    ]
    assert names == ["sip.created", "sip.paused"]
    assert not any(n.startswith("sip.instalment.") for n in names)
