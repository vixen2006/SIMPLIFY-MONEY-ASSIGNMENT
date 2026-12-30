"""
Tests for SIP lifecycle, scheduler, missed-instalment policy, and price failure.

Groups
------
1.  Creation — happy path, bad amount, bad frequency, past date, today is OK
2.  Idempotency — same sip_key twice returns the same SIP
3.  Duplicate SIP creation request sent twice (same sip_key)
4.  Pause / cancel lifecycle
5.  Monthly due-date arithmetic — short months, 31st
6.  Scheduler — daily SIP, three advances fire three instalments
7.  Missed-instalment policy — only the most recent missed date runs
8.  Price source down — instalment held as pending, then skipped when next date arrives
9.  Demo clock — create SIP with start=today, advance one day, fires exactly once
10. Per-user isolation — user A cannot pause/cancel user B's SIP
"""

import datetime
import pytest
import pytest_asyncio
import uuid as _uuid
from decimal import Decimal
from httpx import AsyncClient, ASGITransport


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH",  str(tmp_path / "test.db"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")

    import importlib
    import app.db as db;        importlib.reload(db)
    import app.events as ev;    importlib.reload(ev)
    import app.clock as clk;    importlib.reload(clk)
    import app.sips as sips;    importlib.reload(sips)
    import app.purchases as pur; importlib.reload(pur)
    import app.main as main;    importlib.reload(main)

    # Seed a fixed demo date so tests are deterministic
    clk.set_fake_today(datetime.date(2024, 1, 15))

    # Create tables explicitly — ASGITransport does not trigger the app lifespan
    await db.create_tables()

    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://test"
    ) as ac:
        yield ac


def uid(): return str(_uuid.uuid4())


async def make_sip(client, user_id="alice", amount="500",
                   frequency="daily", start="2024-01-15", sip_key=None):
    return await client.post("/sips", json={
        "user_id": user_id, "amount_inr": amount,
        "frequency": frequency, "start_date": start,
        "sip_key": sip_key or uid(),
    })


async def advance(client):
    return await client.post("/demo/advance-day")


# ---------------------------------------------------------------------------
# 1. Creation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_sip_happy_path(client):
    r = await make_sip(client)
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "active"
    assert d["frequency"] == "daily"
    # Start date is today, so the first instalment runs on creation and
    # next_due advances to tomorrow.
    assert d["next_due"] == "2024-01-16"
    assert d["already_existed"] is False
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert [(e["kind"], e["due_date"]) for e in ledger["entries"]] == [
        ("sip", "2024-01-15")
    ]


@pytest.mark.asyncio
async def test_create_sip_bad_amount(client):
    r = await make_sip(client, amount="-100")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_create_sip_amount_below_minimum(client):
    r = await make_sip(client, amount="5")
    assert r.status_code == 400
    assert "Minimum" in r.json()["detail"]


@pytest.mark.asyncio
async def test_create_sip_bad_frequency(client):
    r = await make_sip(client, frequency="hourly")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_create_sip_past_date_rejected(client):
    r = await make_sip(client, start="2024-01-14")   # yesterday in fake clock
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "past" in detail.lower()
    assert "2024-01-14" in detail


@pytest.mark.asyncio
async def test_create_sip_today_accepted(client):
    """start_date = today must be accepted (not treated as past)."""
    r = await make_sip(client, start="2024-01-15")
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_create_sip_future_date_accepted(client):
    r = await make_sip(client, start="2024-03-01")
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_create_sip_invalid_date_format(client):
    r = await make_sip(client, start="15-01-2024")
    assert r.status_code == 400
    assert "YYYY-MM-DD" in r.json()["detail"]


# ---------------------------------------------------------------------------
# 2 & 3. Idempotency — same sip_key twice
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_same_sip_key_returns_same_sip(client):
    key = uid()
    r1 = await make_sip(client, sip_key=key)
    r2 = await make_sip(client, sip_key=key)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["sip_id"] == r2.json()["sip_id"]
    assert r2.json()["already_existed"] is True


@pytest.mark.asyncio
async def test_duplicate_sip_does_not_create_second_row(client):
    key = uid()
    await make_sip(client, sip_key=key)
    await make_sip(client, sip_key=key)
    sips = (await client.get("/sips", params={"user_id": "alice"})).json()
    assert len(sips) == 1


@pytest.mark.asyncio
async def test_identical_active_sip_with_new_key_returns_existing(client):
    """Same user + amount + frequency + start date + active -> same SIP."""
    r1 = await make_sip(
        client, amount="500", frequency="daily", start="2024-01-16", sip_key=uid()
    )
    assert r1.status_code == 200
    r2 = await make_sip(
        client, amount="500.00", frequency="daily", start="2024-01-16", sip_key=uid()
    )
    assert r2.status_code == 200
    assert r1.json()["sip_id"] == r2.json()["sip_id"]
    assert r2.json()["already_existed"] is True
    sips = (await client.get("/sips", params={"user_id": "alice"})).json()
    assert len(sips) == 1
    # Only one row means no duplicate schedule or double charge later.
    await advance(client)
    adv = await advance(client)   # Jan 16, then Jan 17
    dates = [i["due_date"] for i in adv.json()["instalments_run"] if i["status"] == "completed"]
    assert dates == ["2024-01-17"]
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert [e["due_date"] for e in ledger["entries"]] == ["2024-01-16", "2024-01-17"]


@pytest.mark.asyncio
async def test_cancelled_sip_does_not_block_new_identical_active_sip(client):
    r1 = await make_sip(client, amount="500", frequency="daily", start="2024-01-16", sip_key=uid())
    sip_id = r1.json()["sip_id"]
    await client.post(f"/sips/{sip_id}/cancel", params={"user_id": "alice"})
    r2 = await make_sip(client, amount="500", frequency="daily", start="2024-01-16", sip_key=uid())
    assert r2.status_code == 200
    assert r2.json()["sip_id"] != sip_id
    sips = (await client.get("/sips", params={"user_id": "alice"})).json()
    assert len(sips) == 2
    assert sorted(s["status"] for s in sips) == ["active", "cancelled"]


# ---------------------------------------------------------------------------
# 4. Pause / cancel lifecycle
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pause_active_sip(client):
    sip_id = (await make_sip(client)).json()["sip_id"]
    r = await client.post(f"/sips/{sip_id}/pause", params={"user_id": "alice"})
    assert r.status_code == 200
    assert r.json()["status"] == "paused"


@pytest.mark.asyncio
async def test_cancel_active_sip(client):
    sip_id = (await make_sip(client)).json()["sip_id"]
    r = await client.post(f"/sips/{sip_id}/cancel", params={"user_id": "alice"})
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_paused_sip(client):
    sip_id = (await make_sip(client)).json()["sip_id"]
    await client.post(f"/sips/{sip_id}/pause", params={"user_id": "alice"})
    r = await client.post(f"/sips/{sip_id}/cancel", params={"user_id": "alice"})
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cannot_pause_cancelled_sip(client):
    sip_id = (await make_sip(client)).json()["sip_id"]
    await client.post(f"/sips/{sip_id}/cancel", params={"user_id": "alice"})
    r = await client.post(f"/sips/{sip_id}/pause", params={"user_id": "alice"})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_paused_sip_does_not_run(client):
    """Advance the day while SIP is paused — no instalment should run."""
    sip_id = (await make_sip(client)).json()["sip_id"]
    await client.post(f"/sips/{sip_id}/pause", params={"user_id": "alice"})
    r = await advance(client)
    assert r.json()["instalments_run"] == []


# ---------------------------------------------------------------------------
# 5. Monthly due-date arithmetic
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_monthly_31st_clamps_to_feb(client):
    """Jan 31 monthly SIP → next_due after running must be Feb 29 (2024 is leap year)."""
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 31))

    r = await make_sip(client, frequency="monthly", start="2024-01-31", amount="500")
    adv = await advance(client)   # advances to Feb 1; Jan 31 is due → runs
    sips = (await client.get("/sips", params={"user_id": "alice"})).json()
    assert sips[0]["next_due"] == "2024-02-29"


@pytest.mark.asyncio
async def test_monthly_march_31_clamps_to_april_30(client):
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 3, 31))

    r = await make_sip(client, frequency="monthly", start="2024-03-31", amount="500")
    await advance(client)   # advances to Apr 1; Mar 31 runs
    sips = (await client.get("/sips", params={"user_id": "alice"})).json()
    assert sips[0]["next_due"] == "2024-04-30"


@pytest.mark.asyncio
async def test_monthly_31st_keeps_anchor_day_after_february(client):
    """Jan 31 -> Feb 28 (non-leap) -> Mar 31 -> Apr 30."""
    import app.clock as clk
    clk.set_fake_today(datetime.date(2027, 1, 30))
    await make_sip(client, frequency="monthly", start="2027-01-31", amount="500")

    clk.set_fake_today(datetime.date(2027, 1, 31))
    r1 = await advance(client)   # clock -> Feb 1; Jan 31 runs
    assert {i["due_date"]: i["status"] for i in r1.json()["instalments_run"]} == {
        "2027-01-31": "completed"
    }
    s = (await client.get("/sips", params={"user_id": "alice"})).json()[0]
    assert s["next_due"] == "2027-02-28"

    clk.set_fake_today(datetime.date(2027, 2, 28))
    r2 = await advance(client)   # clock -> Mar 1; Feb 28 runs
    assert {i["due_date"]: i["status"] for i in r2.json()["instalments_run"]} == {
        "2027-02-28": "completed"
    }
    s = (await client.get("/sips", params={"user_id": "alice"})).json()[0]
    assert s["next_due"] == "2027-03-31"

    clk.set_fake_today(datetime.date(2027, 3, 31))
    r3 = await advance(client)   # clock -> Apr 1; Mar 31 runs
    assert {i["due_date"]: i["status"] for i in r3.json()["instalments_run"]} == {
        "2027-03-31": "completed"
    }
    s = (await client.get("/sips", params={"user_id": "alice"})).json()[0]
    assert s["next_due"] == "2027-04-30"


# ---------------------------------------------------------------------------
# 6. Scheduler — three advances fire three instalments
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_three_daily_advances_fire_three_instalments(client):
    """
    Three advances fire three completed instalments (one per day).
    Each advance also skips the prior due date, but the charge count is what matters.
    """
    await make_sip(client, frequency="daily", start="2024-01-15", amount="500")

    completed_counts = []
    for _ in range(3):
        r = await advance(client)
        completed = [i for i in r.json()["instalments_run"] if i["status"] == "completed"]
        completed_counts.append(len(completed))

    assert completed_counts == [1, 1, 1]


@pytest.mark.asyncio
async def test_ledger_has_entries_after_sip_instalments(client):
    """
    Completed SIP instalments must appear in GET /ledger marked as SIP and
    be included in both totals. Use a future start date so the assertion is
    about scheduler-run instalments only.
    """
    await make_sip(client, frequency="daily", start="2024-01-16", amount="500")
    for _ in range(2):
        await advance(client)
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert len(ledger["entries"]) == 2
    assert all(e["kind"] == "sip" for e in ledger["entries"])
    assert [e["due_date"] for e in ledger["entries"]] == ["2024-01-16", "2024-01-17"]
    assert [e["amount_inr"] for e in ledger["entries"]] == ["500", "500"]
    assert ledger["entries"][0]["sip_id"] is not None
    assert ledger["entries"][0]["instalment_id"] is not None
    assert Decimal(ledger["total_amount_inr"]) == Decimal("1000")
    expected_grams = sum(Decimal(e["grams"]) for e in ledger["entries"])
    assert Decimal(ledger["total_grams"]) == expected_grams


@pytest.mark.asyncio
async def test_ledger_combines_purchases_and_sip_instalments_and_skips_uncompleted(client):
    """Purchases + completed SIP instalments share the ledger and totals."""
    qr = (await client.post("/quotes", json={
        "user_id": "alice", "amount_inr": "1000", "quote_key": uid(),
    })).json()
    purchased = (await client.post("/purchases", json={
        "user_id": "alice", "quote_id": qr["quote_id"], "purchase_key": uid(),
    })).json()

    await make_sip(client, frequency="daily", start="2024-01-16", amount="500")
    # Jump ahead so Jan 16 is skipped (missed policy) and Jan 17 completes.
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 16))
    adv = await advance(client)   # as_of Jan 17: Jan 16 skipped, Jan 17 completed
    statuses = {i["due_date"]: i["status"] for i in adv.json()["instalments_run"]}
    assert statuses == {"2024-01-16": "skipped", "2024-01-17": "completed"}

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    kinds = [e["kind"] for e in ledger["entries"]]
    assert kinds.count("purchase") == 1
    assert kinds.count("sip") == 1
    purchase_entry = next(e for e in ledger["entries"] if e["kind"] == "purchase")
    sip_entry = next(e for e in ledger["entries"] if e["kind"] == "sip")
    assert purchase_entry["purchase_id"] == purchased["purchase_id"]
    assert sip_entry["kind"] == "sip"
    assert sip_entry["due_date"] == "2024-01-17"
    assert sip_entry["amount_inr"] == "500"
    assert sip_entry["gold_value_inr"] == "485.44"
    assert sip_entry["gst_inr"] == "14.56"
    assert Decimal(ledger["total_amount_inr"]) == Decimal("1500")
    assert Decimal(ledger["total_grams"]) == (
        Decimal(purchased["grams"]) + Decimal(sip_entry["grams"])
    )


# ---------------------------------------------------------------------------
# 7. Missed-instalment policy
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_only_most_recent_missed_instalment_runs(client):
    """
    SIP starts Jan 15. Clock jumps to Jan 18 without running the scheduler.
    advance_fake_day() moves it to Jan 19, so as_of=Jan 19.
    due_dates = [15,16,17,18,19]: Jan 15–18 are skipped, Jan 19 is completed.
    """
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 15))
    await make_sip(client, frequency="daily", start="2024-01-15", amount="500")

    # Jump clock directly to Jan 18 without advancing day-by-day
    clk.set_fake_today(datetime.date(2024, 1, 18))
    r = await client.post("/demo/advance-day")   # moves to Jan 19; Jan 15–18 are due
    d = r.json()

    statuses = [i["status"] for i in d["instalments_run"]]
    # Jan 15 already ran at creation; Jan 16, 17, 18 → skipped; Jan 19 → completed
    assert statuses.count("skipped") == 3
    assert statuses.count("completed") == 1
    # The completed one must be the most recent due date (Jan 19)
    completed = [i for i in d["instalments_run"] if i["status"] == "completed"]
    assert completed[0]["due_date"] == "2024-01-19"


@pytest.mark.asyncio
async def test_skipped_instalments_have_no_amount(client):
    import app.clock as clk
    clk.set_fake_today(datetime.date(2024, 1, 15))
    await make_sip(client, frequency="daily", start="2024-01-15", amount="500")
    clk.set_fake_today(datetime.date(2024, 1, 17))
    r = await client.post("/demo/advance-day")
    skipped = [i for i in r.json()["instalments_run"] if i["status"] == "skipped"]
    for s in skipped:
        assert s["amount_inr"] is None
        assert s["grams"] is None


# ---------------------------------------------------------------------------
# 8. Price source down
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_price_down_holds_instalment_as_pending(client, monkeypatch):
    """When price source is down, the instalment is recorded as pending."""
    await make_sip(client, frequency="daily", start="2024-01-15", amount="500")

    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    import importlib, app.sips as sips_mod; importlib.reload(sips_mod)

    r = await advance(client)   # advances to Jan 16; Jan 15 skipped, Jan 16 pending
    insts = r.json()["instalments_run"]
    statuses = {i["due_date"]: i["status"] for i in insts}
    # Jan 15 is a missed date (skipped), Jan 16 is the most recent due → pending
    assert statuses["2024-01-16"] == "pending"
    pending = [i for i in insts if i["status"] == "pending"]
    assert len(pending) == 1
    assert pending[0]["amount_inr"] is None


@pytest.mark.asyncio
async def test_pending_instalment_is_retried_not_skipped_when_price_recovers(client, monkeypatch):
    """
    Price is down when Jan 16 is due -> Jan 16 pending, next_due stays Jan 16.
    Price recovers -> advance to Jan 17: pending Jan 16 is retried and
    completed (never skipped), then Jan 17 runs.
    """
    await make_sip(client, frequency="daily", start="2024-01-15", amount="500")
    # Jan 15 ran at creation.

    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    import importlib, app.sips as sips_mod; importlib.reload(sips_mod)
    r1 = await advance(client)
    statuses1 = {i["due_date"]: i["status"] for i in r1.json()["instalments_run"]}
    assert statuses1["2024-01-16"] == "pending"

    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")
    importlib.reload(sips_mod)
    r2 = await advance(client)
    statuses2 = {i["due_date"]: i["status"] for i in r2.json()["instalments_run"]}
    assert statuses2.get("2024-01-16") == "completed"
    assert statuses2.get("2024-01-16") != "skipped"
    assert statuses2.get("2024-01-17") == "completed"


# ---------------------------------------------------------------------------
# 9. Demo clock — create today, advance once, fires exactly once
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sip_created_today_runs_first_instalment_on_creation(client):
    """
    start_date = today (Jan 15): the first instalment runs immediately on
    creation, advances next_due to Jan 16, and appears in the ledger.
    The first advance then runs Jan 16 — Jan 15 is never skipped.
    """
    r = await make_sip(client, start="2024-01-15", frequency="daily", amount="500")
    assert r.status_code == 200
    assert r.json()["next_due"] == "2024-01-16"

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert [(e["kind"], e["due_date"], e["amount_inr"]) for e in ledger["entries"]] == [
        ("sip", "2024-01-15", "500")
    ]

    adv = await advance(client)
    insts = adv.json()["instalments_run"]
    statuses = {i["due_date"]: i["status"] for i in insts}
    assert statuses == {"2024-01-16": "completed"}

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert [e["due_date"] for e in ledger["entries"]] == ["2024-01-15", "2024-01-16"]
    assert all(e["kind"] == "sip" for e in ledger["entries"])


@pytest.mark.asyncio
async def test_sip_created_today_price_down_keeps_first_instalment_pending(client, monkeypatch):
    """Price down at creation: first instalment is pending, never skipped."""
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    r = await make_sip(client, start="2024-01-15", frequency="daily", amount="500")
    assert r.status_code == 200
    assert r.json()["next_due"] == "2024-01-15"
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert ledger["entries"] == []

    # Still down the next day: the pending first date stays pending.
    adv1 = await advance(client)
    statuses1 = {i["due_date"]: i["status"] for i in adv1.json()["instalments_run"]}
    assert statuses1 == {"2024-01-15": "pending"}

    # Price recovers: Jan 15 is retried and completed, not skipped.
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")
    adv2 = await advance(client)
    statuses2 = {i["due_date"]: i["status"] for i in adv2.json()["instalments_run"]}
    assert statuses2["2024-01-15"] == "completed"
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert [(e["kind"], e["due_date"]) for e in ledger["entries"]] == [
        ("sip", "2024-01-15"),
        ("sip", "2024-01-17"),
    ]


@pytest.mark.asyncio
async def test_advancing_twice_does_not_double_charge(client):
    """
    Two advances must not charge the same date twice.
    First advance (→ Jan 16): Jan 15 skipped, Jan 16 completed.
    Second advance (→ Jan 17): Jan 16 already done (not charged again), Jan 17 completed.
    """
    await make_sip(client, start="2024-01-15", frequency="daily", amount="500")

    r1 = await advance(client)   # → Jan 16
    r2 = await advance(client)   # → Jan 17

    dates1 = {i["due_date"]: i["status"] for i in r1.json()["instalments_run"]}
    dates2 = {i["due_date"]: i["status"] for i in r2.json()["instalments_run"]}

    # Jan 16 must be completed exactly once
    assert dates1.get("2024-01-16") == "completed"
    # Jan 16 must not appear as a new completed charge in the second advance
    assert dates2.get("2024-01-16") != "completed" or "2024-01-16" not in dates2
    # Jan 17 must be the new completed instalment
    assert dates2.get("2024-01-17") == "completed"


# ---------------------------------------------------------------------------
# 10. Per-user isolation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_user_cannot_pause_other_users_sip(client):
    sip_id = (await make_sip(client, user_id="alice")).json()["sip_id"]
    r = await client.post(f"/sips/{sip_id}/pause", params={"user_id": "bob"})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_user_cannot_cancel_other_users_sip(client):
    sip_id = (await make_sip(client, user_id="alice")).json()["sip_id"]
    r = await client.post(f"/sips/{sip_id}/cancel", params={"user_id": "bob"})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_sip_list_shows_only_own_sips(client):
    await make_sip(client, user_id="alice")
    await make_sip(client, user_id="bob")
    alice_sips = (await client.get("/sips", params={"user_id": "alice"})).json()
    assert len(alice_sips) == 1
    assert alice_sips[0]["user_id"] == "alice"


# ---------------------------------------------------------------------------
# 11. Atomic scheduler — concurrent runs
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_concurrent_scheduler_runs_charge_due_date_once(client):
    """Two scheduler runs racing on the same due date must charge it once."""
    import asyncio
    import json

    r = await make_sip(client, frequency="daily", start="2024-01-16", amount="500")
    sip_id = r.json()["sip_id"]

    import app.sips as sips_mod
    import app.events as ev_mod

    due = datetime.date(2024, 1, 16)
    out1, out2 = await asyncio.gather(
        sips_mod.run_due_instalments(sip_id, due),
        sips_mod.run_due_instalments(sip_id, due),
    )
    completed = [i for batch in (out1, out2) for i in batch if i.status == "completed"]
    assert len(completed) == 1

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert [(e["kind"], e["due_date"]) for e in ledger["entries"]] == [
        ("sip", "2024-01-16")
    ]
    assert Decimal(ledger["total_amount_inr"]) == Decimal("500")

    with open(ev_mod._LOG_PATH, encoding="utf-8") as f:
        events = [json.loads(line) for line in f if line.strip()]
    completed_events = [
        e for e in events
        if e["event"] == "sip.instalment.completed"
        and e["data"]["due_date"] == "2024-01-16"
    ]
    assert len(completed_events) == 1

    s = (await client.get("/sips", params={"user_id": "alice"})).json()[0]
    assert s["next_due"] == "2024-01-17"


@pytest.mark.asyncio
async def test_concurrent_scheduler_runs_complete_pending_once(client, monkeypatch):
    """A pending instalment is charged exactly once by racing retries."""
    import asyncio

    r = await make_sip(client, frequency="daily", start="2024-01-16", amount="500")
    sip_id = r.json()["sip_id"]

    import app.sips as sips_mod

    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    first = await sips_mod.run_due_instalments(sip_id, datetime.date(2024, 1, 16))
    assert [i.status for i in first] == ["pending"]

    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")
    out1, out2 = await asyncio.gather(
        sips_mod.run_due_instalments(sip_id, datetime.date(2024, 1, 16)),
        sips_mod.run_due_instalments(sip_id, datetime.date(2024, 1, 16)),
    )
    completed = [i for batch in (out1, out2) for i in batch if i.status == "completed"]
    assert len(completed) == 1

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert [(e["kind"], e["due_date"]) for e in ledger["entries"]] == [
        ("sip", "2024-01-16")
    ]
    s = (await client.get("/sips", params={"user_id": "alice"})).json()[0]
    assert s["next_due"] == "2024-01-17"


# ---------------------------------------------------------------------------
# 12. sip_key uniqueness per user + existing DB migration
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_users_can_use_same_sip_key(client):
    r1 = await make_sip(client, user_id="alice", sip_key="shared-key")
    r2 = await make_sip(client, user_id="bob", sip_key="shared-key")
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["sip_id"] != r2.json()["sip_id"]
    assert r1.json()["already_existed"] is False
    assert r2.json()["already_existed"] is False

    # Same user reusing their own key still gets their own existing SIP.
    r3 = await make_sip(client, user_id="alice", sip_key="shared-key")
    assert r3.status_code == 200
    assert r3.json()["sip_id"] == r1.json()["sip_id"]
    assert r3.json()["already_existed"] is True

    alice = (await client.get("/sips", params={"user_id": "alice"})).json()
    bob = (await client.get("/sips", params={"user_id": "bob"})).json()
    assert [s["sip_id"] for s in alice] == [r1.json()["sip_id"]]
    assert [s["sip_id"] for s in bob] == [r2.json()["sip_id"]]


@pytest.mark.asyncio
async def test_create_tables_migrates_old_global_sip_key_uniqueness(tmp_path, monkeypatch):
    """An existing DB with global UNIQUE(sip_key) is rebuilt safely in place."""
    import aiosqlite
    import importlib

    db_file = tmp_path / "old.db"
    async with aiosqlite.connect(db_file) as conn:
        await conn.executescript("""
            CREATE TABLE sips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sip_key TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL,
                amount_inr TEXT NOT NULL,
                frequency TEXT NOT NULL CHECK(frequency IN ('daily','weekly','monthly')),
                start_date TEXT NOT NULL,
                next_due TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active'
                       CHECK(status IN ('active','paused','cancelled')),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );
            CREATE INDEX idx_sips_user ON sips(user_id);
            CREATE TABLE sip_instalments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sip_id INTEGER NOT NULL REFERENCES sips(id),
                user_id TEXT NOT NULL,
                due_date TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('completed','skipped','pending')),
                amount_inr TEXT, grams TEXT, price_per_gram TEXT, note TEXT,
                executed_at TEXT,
                UNIQUE(sip_id, due_date)
            );
            INSERT INTO sips (sip_key, user_id, amount_inr, frequency, start_date, next_due)
            VALUES ('old-key', 'alice', '500', 'daily', '2024-01-16', '2024-01-16');
            INSERT INTO sip_instalments
                (sip_id, user_id, due_date, status, amount_inr, grams, price_per_gram)
            VALUES (1, 'alice', '2024-01-16', 'completed', '500', '0.0395', '12646.59');
        """)
        await conn.commit()

    # Prove the old schema rejects another user reusing the key.
    async with aiosqlite.connect(db_file) as conn:
        with pytest.raises(aiosqlite.IntegrityError):
            await conn.execute(
                "INSERT INTO sips (sip_key, user_id, amount_inr, frequency, start_date, next_due) "
                "VALUES ('old-key', 'bob', '500', 'daily', '2024-01-16', '2024-01-16')"
            )

    monkeypatch.setenv("DB_PATH", str(db_file))
    import app.db as db
    importlib.reload(db)
    await db.create_tables()

    async with aiosqlite.connect(db_file) as conn:
        conn.row_factory = aiosqlite.Row
        sips_rows = await (await conn.execute("SELECT * FROM sips")).fetchall()
        assert [(r["id"], r["sip_key"], r["user_id"], r["amount_inr"]) for r in sips_rows] == [
            (1, "old-key", "alice", "500")
        ]
        inst = await (
            await conn.execute("SELECT * FROM sip_instalments WHERE sip_id = 1")
        ).fetchone()
        assert inst is not None and inst["status"] == "completed"

        await conn.execute(
            "INSERT INTO sips (sip_key, user_id, amount_inr, frequency, start_date, next_due) "
            "VALUES ('old-key', 'bob', '700', 'daily', '2024-01-16', '2024-01-16')"
        )
        await conn.commit()
        with pytest.raises(aiosqlite.IntegrityError):
            await conn.execute(
                "INSERT INTO sips (sip_key, user_id, amount_inr, frequency, start_date, next_due) "
                "VALUES ('old-key', 'alice', '900', 'daily', '2024-01-16', '2024-01-16')"
            )
        await conn.rollback()

    # Migration is idempotent and leaves FK integrity intact.
    await db.create_tables()
    async with aiosqlite.connect(db_file) as conn:
        rows = await (await conn.execute("SELECT id, user_id FROM sips ORDER BY id")).fetchall()
        assert rows == [(1, "alice"), (2, "bob")]
        fk = await (await conn.execute("PRAGMA foreign_key_check")).fetchall()
        assert fk == []


# ---------------------------------------------------------------------------
# 13. Runtime demo price-source switch (no restart)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_demo_price_switch_toggles_failure_without_restart(client):
    r = await make_sip(client, frequency="daily", start="2024-01-16", amount="500")
    assert r.status_code == 200

    # Initial state: price source OK.
    state = await client.get("/demo/price-source")
    assert state.json() == {"price_source_down": False}

    # Flip switch via the demo endpoint; no reload or restart.
    resp = await client.post("/demo/price-source", params={"down": True})
    assert resp.status_code == 200
    assert resp.json() == {"price_source_down": True}

    adv = await advance(client)   # true date Jan 16, price is down
    statuses = {i["due_date"]: i["status"] for i in adv.json()["instalments_run"]}
    assert statuses == {"2024-01-16": "pending"}

    # Quotes respect the same live switch.
    q = await client.post("/quotes", json={
        "user_id": "alice", "amount_inr": "100", "quote_key": uid(),
    })
    assert q.status_code == 503

    # Flip back; the pending instalment retries and completes immediately.
    resp2 = await client.post("/demo/price-source", params={"down": False})
    assert resp2.json() == {"price_source_down": False}

    adv2 = await advance(client)
    statuses2 = {i["due_date"]: i["status"] for i in adv2.json()["instalments_run"]}
    assert statuses2["2024-01-16"] == "completed"

    # And a new quote works again without restart.
    q2 = await client.post("/quotes", json={
        "user_id": "alice", "amount_inr": "100", "quote_key": uid(),
    })
    assert q2.status_code == 200
    assert q2.json()["amount_inr"] == "100"

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    # Jan 16 completed on recovery, then Jan 17 (now due) ran in the same advance.
    assert [e["due_date"] for e in ledger["entries"]] == ["2024-01-16", "2024-01-17"]
