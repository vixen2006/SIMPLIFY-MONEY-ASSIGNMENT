"""
Tests for purchase and ledger logic (Step 2).

Each test gets its own temporary SQLite file so tests never share state.
We test through the FastAPI routes (via httpx.AsyncClient) rather than
calling purchases.py directly, so the full request/response contract is
covered.

Groups
------
1. Quote creation               — happy path, bad amounts
2. Purchase confirmation        — happy path, wrong user, already confirmed
3. Idempotency                  — same quote_key twice, same purchase_key twice
4. Concurrent double-confirm    — two tasks confirming the same quote
5. Per-user isolation           — user A cannot see or use user B's quotes
6. Ledger                       — entries appear, totals are correct
"""

import asyncio
import os
import uuid as _uuid
import pytest
import pytest_asyncio
from decimal import Decimal
from httpx import AsyncClient, ASGITransport


# ---------------------------------------------------------------------------
# App fixture — fresh DB for every test
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    """
    Spin up the FastAPI app pointed at a temp SQLite file.
    Each test gets an isolated database.
    """
    db_file = str(tmp_path / "test.db")
    monkeypatch.setenv("DB_PATH", db_file)

    # Re-import app after env is patched so db.py picks up the new DB_PATH
    import importlib
    import app.db as db_mod
    importlib.reload(db_mod)
    import app.purchases as pur_mod
    importlib.reload(pur_mod)
    import app.main as main_mod
    importlib.reload(main_mod)

    await db_mod.create_tables()
    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app), base_url="http://test"
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def uid() -> str:
    return str(_uuid.uuid4())


async def get_quote(client, user_id="alice", amount="500", quote_key=None):
    return await client.post("/quotes", json={
        "user_id": user_id,
        "amount_inr": amount,
        "quote_key": quote_key or uid(),
    })


async def confirm(client, user_id, quote_id, purchase_key=None):
    return await client.post("/purchases", json={
        "user_id": user_id,
        "quote_id": quote_id,
        "purchase_key": purchase_key or uid(),
    })


# ---------------------------------------------------------------------------
# 1. Quote creation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_quote_happy_path(client):
    r = await get_quote(client, amount="500")
    assert r.status_code == 200
    data = r.json()
    assert data["amount_inr"] == "500"
    assert data["grams"] == "0.0383"       # spec value at ₹12,646.59
    assert data["gst_inr"] == "14.56"
    assert data["already_existed"] is False


@pytest.mark.asyncio
async def test_quote_spec_10_rupees(client):
    r = await get_quote(client, amount="10")
    assert r.status_code == 200
    d = r.json()
    assert d["gold_value_inr"] == "9.71"
    assert d["gst_inr"] == "0.29"
    assert d["grams"] == "0.0007"


@pytest.mark.asyncio
async def test_quote_spec_333_33(client):
    r = await get_quote(client, amount="333.33")
    assert r.status_code == 200
    assert r.json()["grams"] == "0.0255"


@pytest.mark.asyncio
async def test_quote_below_minimum(client):
    r = await get_quote(client, amount="5")
    assert r.status_code == 400
    assert "Minimum" in r.json()["detail"]


@pytest.mark.asyncio
async def test_quote_above_maximum(client):
    r = await get_quote(client, amount="100000000000")
    assert r.status_code == 400
    assert "Maximum" in r.json()["detail"]


@pytest.mark.asyncio
async def test_quote_negative(client):
    r = await get_quote(client, amount="-500")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_quote_zero(client):
    r = await get_quote(client, amount="0")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_quote_non_numeric(client):
    r = await get_quote(client, amount="abc")
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# 2. Purchase confirmation — happy path and error cases
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_purchase_happy_path(client):
    qr = (await get_quote(client, user_id="alice", amount="1000")).json()
    pr = await confirm(client, "alice", qr["quote_id"])
    assert pr.status_code == 200
    data = pr.json()
    assert data["amount_inr"] == "1000"
    assert data["grams"] == qr["grams"]
    assert data["already_existed"] is False


@pytest.mark.asyncio
async def test_purchase_wrong_user_cannot_use_quote(client):
    """bob must not be able to confirm alice's quote."""
    qr = (await get_quote(client, user_id="alice", amount="500")).json()
    pr = await confirm(client, "bob", qr["quote_id"])
    assert pr.status_code == 400


@pytest.mark.asyncio
async def test_purchase_cannot_confirm_twice_different_key(client):
    """Confirming a quote a second time with a NEW purchase_key must fail."""
    qr = (await get_quote(client, user_id="alice", amount="500")).json()
    r1 = await confirm(client, "alice", qr["quote_id"])
    assert r1.status_code == 200
    r2 = await confirm(client, "alice", qr["quote_id"])   # new key auto-generated
    assert r2.status_code == 400
    assert "already been used" in r2.json()["detail"]


# ---------------------------------------------------------------------------
# 3. Idempotency
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_same_quote_key_returns_same_quote(client):
    """Sending the same quote_key twice must return the same quote_id."""
    key = uid()
    r1 = await get_quote(client, amount="500", quote_key=key)
    r2 = await get_quote(client, amount="500", quote_key=key)
    assert r1.status_code == 200
    assert r2.status_code == 200
    d1, d2 = r1.json(), r2.json()
    assert d1["quote_id"] == d2["quote_id"]
    assert d2["already_existed"] is True


@pytest.mark.asyncio
async def test_same_purchase_key_returns_same_purchase(client):
    """Sending the same purchase_key twice must return the same purchase_id."""
    qr = (await get_quote(client, user_id="alice", amount="500")).json()
    pkey = uid()
    r1 = await confirm(client, "alice", qr["quote_id"], purchase_key=pkey)
    r2 = await confirm(client, "alice", qr["quote_id"], purchase_key=pkey)
    assert r1.status_code == 200
    assert r2.status_code == 200
    d1, d2 = r1.json(), r2.json()
    assert d1["purchase_id"] == d2["purchase_id"]
    assert d2["already_existed"] is True


@pytest.mark.asyncio
async def test_same_purchase_key_does_not_add_ledger_entry(client):
    """A replayed purchase_key must not create a second ledger entry."""
    qr = (await get_quote(client, user_id="alice", amount="500")).json()
    pkey = uid()
    await confirm(client, "alice", qr["quote_id"], purchase_key=pkey)
    await confirm(client, "alice", qr["quote_id"], purchase_key=pkey)

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert len(ledger["entries"]) == 1


# ---------------------------------------------------------------------------
# 4. Concurrent double-confirm (two tasks, same quote, different keys)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_concurrent_double_confirm_only_one_succeeds(client):
    """
    Fire two confirmations of the same quote concurrently.
    Exactly one must succeed (200) and the other must fail (400).
    """
    qr = (await get_quote(client, user_id="alice", amount="500")).json()

    r1, r2 = await asyncio.gather(
        confirm(client, "alice", qr["quote_id"], purchase_key=uid()),
        confirm(client, "alice", qr["quote_id"], purchase_key=uid()),
        return_exceptions=False,
    )

    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [200, 400], (
        f"Expected exactly one success; got {r1.status_code} and {r2.status_code}"
    )

    # Ledger must have exactly one entry
    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert len(ledger["entries"]) == 1


# ---------------------------------------------------------------------------
# 5. Per-user isolation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ledger_isolation(client):
    """alice's ledger must not contain bob's purchases."""
    await get_quote(client, user_id="alice", amount="500")
    qb = (await get_quote(client, user_id="bob", amount="1000")).json()
    await confirm(client, "bob", qb["quote_id"])

    ledger_alice = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert ledger_alice["entries"] == []


@pytest.mark.asyncio
async def test_users_see_only_own_entries(client):
    """After both buy, each ledger contains only their own purchase."""
    qa = (await get_quote(client, user_id="alice", amount="500")).json()
    qb = (await get_quote(client, user_id="bob", amount="2000")).json()
    await confirm(client, "alice", qa["quote_id"])
    await confirm(client, "bob", qb["quote_id"])

    la = (await client.get("/ledger", params={"user_id": "alice"})).json()
    lb = (await client.get("/ledger", params={"user_id": "bob"})).json()

    assert len(la["entries"]) == 1
    assert la["entries"][0]["amount_inr"] == "500"
    assert len(lb["entries"]) == 1
    assert lb["entries"][0]["amount_inr"] == "2000"


# ---------------------------------------------------------------------------
# 6. Ledger totals
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ledger_totals_accumulate(client):
    """After two purchases, total_amount_inr and total_grams must be correct."""
    for amount in ("500", "1000"):
        qr = (await get_quote(client, user_id="alice", amount=amount)).json()
        await confirm(client, "alice", qr["quote_id"])

    ledger = (await client.get("/ledger", params={"user_id": "alice"})).json()
    assert len(ledger["entries"]) == 2
    assert Decimal(ledger["total_amount_inr"]) == Decimal("1500")
    # total_grams must equal sum of individual entries
    expected_grams = sum(Decimal(e["grams"]) for e in ledger["entries"])
    assert Decimal(ledger["total_grams"]) == expected_grams


@pytest.mark.asyncio
async def test_empty_ledger(client):
    ledger = (await client.get("/ledger", params={"user_id": "nobody"})).json()
    assert ledger["entries"] == []
    assert ledger["total_grams"] == "0"
    assert ledger["total_amount_inr"] == "0"
