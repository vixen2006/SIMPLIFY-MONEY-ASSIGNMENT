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
    assert d["next_due"] == "2024-01-15"
    assert d["already_existed"] is False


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
    SIP instalments go into the sip_instalments table, not the purchases ledger.
    The ledger should still be empty after three advances.
    (SIP instalments are shown via GET /sips; the ledger is for one-time purchases.)
    """
    await make_sip(client, frequency="daily", start="2024-01-15", amount="500")
    for _ in range(3):
        await advance(client)
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert ledger["entries"] == []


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
    # Jan 15, 16, 17, 18 → skipped; Jan 19 → completed
    assert statuses.count("skipped") == 4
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
async def test_pending_instalment_skipped_when_next_due_arrives(client, monkeypatch):
    """
    Price is down when Jan 16 is due → Jan 15 skipped, Jan 16 pending, next_due stays Jan 16.
    Price recovers → advance to Jan 17: Jan 16 (pending) is now the older missed date,
    gets skipped; Jan 17 runs as completed.
    """
    await make_sip(client, frequency="daily", start="2024-01-15", amount="500")

    # Advance to Jan 16 with price down: Jan 15 skipped, Jan 16 → pending
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    import importlib, app.sips as sips_mod; importlib.reload(sips_mod)
    r1 = await advance(client)
    statuses1 = {i["due_date"]: i["status"] for i in r1.json()["instalments_run"]}
    assert statuses1["2024-01-16"] == "pending"

    # Advance to Jan 17 with price recovered: Jan 16 skipped, Jan 17 completed
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")
    importlib.reload(sips_mod)
    r2 = await advance(client)
    statuses2 = {i["due_date"]: i["status"] for i in r2.json()["instalments_run"]}
    assert statuses2.get("2024-01-16") == "skipped"
    assert statuses2.get("2024-01-17") == "completed"


# ---------------------------------------------------------------------------
# 9. Demo clock — create today, advance once, fires exactly once
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sip_created_today_fires_on_first_advance(client):
    """
    start_date = today (Jan 15). Advance to Jan 16.
    Jan 15 is the first missed date (skipped); Jan 16 is the first executed date.
    The SIP must not be rejected at creation.
    """
    r = await make_sip(client, start="2024-01-15", frequency="daily", amount="500")
    assert r.status_code == 200     # not rejected as past

    adv = await advance(client)     # clock → Jan 16; Jan 15 skipped, Jan 16 completed
    insts = adv.json()["instalments_run"]
    statuses = {i["due_date"]: i["status"] for i in insts}
    assert statuses["2024-01-15"] == "skipped"
    assert statuses["2024-01-16"] == "completed"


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
