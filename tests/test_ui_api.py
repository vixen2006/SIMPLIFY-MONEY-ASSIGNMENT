"""
Tests for the read endpoints and static assets used by the Penny app UI.

Covers:
  - GET / serves the real UI and the CSS/JS assets are reachable
  - GET /price returns the 24K (99.9%) price and 503 when the source is down
  - GET /chat/history returns per-user history and pending action, isolated
    between users
"""

import datetime

import pytest
import pytest_asyncio
import uuid as _uuid
from httpx import AsyncClient, ASGITransport


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "0")

    import importlib
    import app.db as db;        importlib.reload(db)
    import app.events as ev;    importlib.reload(ev)
    import app.clock as clk;    importlib.reload(clk)
    import app.memory as mem;   importlib.reload(mem)
    import app.intent as intent; importlib.reload(intent)
    import app.sips as sips;    importlib.reload(sips)
    import app.purchases as pur; importlib.reload(pur)
    import app.chat as chat;    importlib.reload(chat)
    import app.main as main;    importlib.reload(main)

    clk.set_fake_today(datetime.date(2024, 1, 15))
    await db.create_tables()

    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://test"
    ) as ac:
        yield ac


def uid():
    return str(_uuid.uuid4())


@pytest.mark.asyncio
async def test_root_serves_real_ui_and_static_assets(client):
    r = await client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    html = r.text
    assert "/static/style.css" in html
    assert "/static/app.js" in html
    # The old design-preview sample content must be gone.
    assert "design preview" not in html.lower()

    css = await client.get("/static/style.css")
    assert css.status_code == 200
    assert "prefers-reduced-motion" in css.text

    js = await client.get("/static/app.js")
    assert js.status_code == 200
    assert "textContent" in js.text
    # Intent/source labels stay in the API/logs, not in chat bubbles.
    assert "msg-meta" not in js.text
    assert "msg-meta" not in css.text


@pytest.mark.asyncio
async def test_price_endpoint_and_runtime_failure_switch(client):
    r = await client.get("/price")
    assert r.status_code == 200
    data = r.json()
    assert data["purity"] == "24K (99.9%)"
    assert data["price_per_gram"]

    down = await client.post("/demo/price-source", params={"down": "true"})
    assert down.json()["price_source_down"] is True
    r_down = await client.get("/price")
    assert r_down.status_code == 503

    up = await client.post("/demo/price-source", params={"down": "false"})
    assert up.json()["price_source_down"] is False
    assert (await client.get("/price")).status_code == 200


@pytest.mark.asyncio
async def test_chat_history_and_pending_are_per_user(client):
    alice = "alice-" + uid()[:8]
    bob = "bob-" + uid()[:8]

    # Fresh history and no pending action.
    h = (await client.get("/chat/history", params={"user_id": alice})).json()
    assert h["messages"] == []
    assert h["pending"] is None

    # Alice starts a pending purchase through the real chat API.
    r = await client.post("/chat", json={
        "user_id": alice,
        "message": "buy gold for 100",
        "is_first_message": True,
    })
    assert r.status_code == 200
    assert r.json()["action"] == "show_quote"

    h = (await client.get("/chat/history", params={"user_id": alice})).json()
    assert len(h["messages"]) >= 2
    assert h["messages"][0]["role"] == "user"
    assert "100" in h["messages"][0]["content"]
    assert h["pending"]["kind"] == "buy"
    assert h["pending"]["amount"] == "100"
    assert h["pending"]["status"] == "quoted"

    # Bob must not see Alice's messages or pending action.
    hb = (await client.get("/chat/history", params={"user_id": bob})).json()
    assert hb["messages"] == []
    assert hb["pending"] is None
