"""
FastAPI application entry point.

Routes
------
GET  /                    -> plain HTML demo page
POST /chat                -> chat endpoint (intent detection + action)
POST /quotes              -> create (or retrieve) a price quote
POST /purchases           -> confirm a quote and record the purchase
GET  /ledger              -> list all purchases for a user
POST /sips                -> create a SIP
GET  /sips                -> list SIPs for a user
POST /sips/{id}/pause     -> pause an active SIP
POST /sips/{id}/cancel    -> cancel an active or paused SIP
POST /demo/advance-day    -> (demo only) advance the clock by one day and run due instalments
GET  /demo/date           -> current demo clock date

All monetary values travel as strings to avoid JSON float conversion.
"""

import datetime
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from app.chat import handle_chat
from app.clock import advance_fake_day, set_fake_today, today
from app.db import create_tables
from app.models import (
    AdvanceDayResponse,
    ChatRequest,
    ChatResponse,
    ErrorResponse,
    LedgerResponse,
    PurchaseRequest,
    PurchaseResponse,
    QuoteRequest,
    QuoteResponse,
    SipCreateRequest,
    SipResponse,
)
from app.money import GoldCalculationError
from app.purchases import confirm_purchase, create_quote, get_ledger
from app.sips import (
    SipError,
    cancel_sip,
    create_sip,
    list_sips,
    pause_sip,
    run_all_due_instalments,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("goldbot.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_tables()
    set_fake_today(datetime.date.today())
    groq_set = bool(os.getenv("GROQ_API_KEY", "").strip())
    gemini_set = bool(os.getenv("GEMINI_API_KEY", "").strip())
    active = "groq" if groq_set else ("gemini" if gemini_set else "rules-only")
    logger.info(
        "startup: LLM keys — GROQ_API_KEY=%s, GEMINI_API_KEY=%s (provider=%s)",
        "set" if groq_set else "missing",
        "set" if gemini_set else "missing",
        active,
    )
    logger.info("startup: tables ready, demo clock seeded to %s", today())
    yield
    logger.info("shutdown")


app = FastAPI(title="Gold Bot", version="0.4.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------

@app.post("/chat", response_model=ChatResponse)
async def post_chat(req: ChatRequest):
    result = await handle_chat(
        user_id=req.user_id,
        message=req.message,
        quote_id=req.quote_id,
        sip_id=req.sip_id,
        is_first_message=req.is_first_message,
    )
    return ChatResponse(**result)


# ---------------------------------------------------------------------------
# Purchases
# ---------------------------------------------------------------------------

@app.post("/quotes", response_model=QuoteResponse, responses={400: {"model": ErrorResponse}})
async def post_quote(req: QuoteRequest):
    try:
        return await create_quote(req.user_id, req.amount_inr, req.quote_key)
    except GoldCalculationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/purchases", response_model=PurchaseResponse, responses={400: {"model": ErrorResponse}})
async def post_purchase(req: PurchaseRequest):
    try:
        return await confirm_purchase(req.user_id, req.quote_id, req.purchase_key)
    except GoldCalculationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/ledger", response_model=LedgerResponse)
async def get_user_ledger(user_id: str = Query(..., min_length=1, max_length=64)):
    return await get_ledger(user_id)


# ---------------------------------------------------------------------------
# SIPs
# ---------------------------------------------------------------------------

@app.post("/sips", response_model=SipResponse, responses={400: {"model": ErrorResponse}})
async def post_sip(req: SipCreateRequest):
    try:
        return await create_sip(
            req.user_id, req.amount_inr, req.frequency, req.start_date, req.sip_key
        )
    except (SipError, GoldCalculationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/sips", response_model=list[SipResponse])
async def get_sips(user_id: str = Query(..., min_length=1, max_length=64)):
    return await list_sips(user_id)


@app.post("/sips/{sip_id}/pause", response_model=SipResponse, responses={400: {"model": ErrorResponse}})
async def post_pause_sip(sip_id: int, user_id: str = Query(..., min_length=1, max_length=64)):
    try:
        return await pause_sip(user_id, sip_id)
    except SipError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/sips/{sip_id}/cancel", response_model=SipResponse, responses={400: {"model": ErrorResponse}})
async def post_cancel_sip(sip_id: int, user_id: str = Query(..., min_length=1, max_length=64)):
    try:
        return await cancel_sip(user_id, sip_id)
    except SipError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------------------------------------------------------------------------
# Demo endpoints
# ---------------------------------------------------------------------------

@app.post("/demo/advance-day", response_model=AdvanceDayResponse)
async def advance_day():
    new_date = advance_fake_day()
    instalments = await run_all_due_instalments(as_of=new_date)
    return AdvanceDayResponse(new_date=new_date.isoformat(), instalments_run=instalments)


@app.get("/demo/date")
async def get_demo_date():
    return {"date": today().isoformat()}


# ---------------------------------------------------------------------------
# Demo HTML page
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def demo_page():
    return HTMLResponse(content=_HTML)


_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Gold Bot Demo</title>
<style>
  body { font-family: sans-serif; max-width: 760px; margin: 40px auto; padding: 0 16px; }
  h2 { margin-top: 32px; border-bottom: 1px solid #ddd; padding-bottom: 4px; }
  input, select { padding: 6px; margin: 4px 0; width: 100%; box-sizing: border-box; }
  button { padding: 8px 16px; margin: 4px 2px; cursor: pointer; }
  .card { border: 1px solid #ccc; border-radius: 6px; padding: 16px; margin: 12px 0; background: #fafafa; }
  .card p { margin: 4px 0; }
  .ok  { color: #080; }
  .err { color: #c00; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 0.88em; }
  th, td { border: 1px solid #ddd; padding: 5px 8px; text-align: left; }
  th { background: #f0f0f0; }
  .demo-bar { background: #fffbe6; border: 1px solid #ffe58f; border-radius: 6px;
              padding: 12px 16px; margin-bottom: 16px; }
  #demoDate { font-weight: bold; font-size: 1.1em; }
  .tag-active    { color: #080; font-weight: bold; }
  .tag-paused    { color: #a60; font-weight: bold; }
  .tag-cancelled { color: #888; }
  /* Chat */
  #chatWindow { border: 1px solid #ccc; border-radius: 6px; height: 300px;
                overflow-y: auto; padding: 12px; background: #fff; margin-bottom: 8px; }
  .msg { margin: 6px 0; line-height: 1.5; }
  .msg.user { text-align: right; }
  .msg.user span { background: #0066cc; color: #fff; border-radius: 12px 12px 2px 12px;
                   padding: 6px 12px; display: inline-block; max-width: 80%; white-space: pre-wrap; }
  .msg.bot span  { background: #f0f0f0; color: #111; border-radius: 12px 12px 12px 2px;
                   padding: 6px 12px; display: inline-block; max-width: 80%; white-space: pre-wrap; }
  .intent-tag { font-size: 0.72em; color: #999; margin-left: 6px; }
  #chatRow { display: flex; gap: 6px; }
  #chatInput { flex: 1; padding: 8px; }
</style>
</head>
<body>

<h1>Gold Bot — Demo</h1>

<div class="demo-bar">
  <b>Demo controls</b><br>
  User:&nbsp;
  <select id="userSelect" onchange="onUserChange()" style="width:auto;display:inline-block;">
    <option value="alice">alice</option>
    <option value="bob">bob</option>
    <option value="carol">carol</option>
  </select>
  &nbsp;&nbsp; Demo date: <span id="demoDate">…</span> &nbsp;&nbsp;
  <button onclick="advanceDay()">&#9654; Advance one day</button>
  &nbsp;&nbsp;
  Price source:
  <select id="priceSwitch" onchange="setPriceNote()" style="width:auto;display:inline-block;">
    <option value="0">&#10004; OK</option>
    <option value="1">&#10008; Down</option>
  </select>
  <span id="demoStatus" style="margin-left:12px;" class="ok"></span>
</div>

<p id="status" class="ok"></p>

<!-- CHAT -->
<h2>Chat</h2>
<div id="chatWindow"></div>
<div id="chatRow">
  <input id="chatInput" type="text"
         placeholder="e.g. 'Buy gold worth 500' or 'Set up a monthly SIP of 1000'"
         onkeydown="if(event.key==='Enter')sendChat()" />
  <button onclick="sendChat()">Send</button>
</div>

<!-- ONE-TIME PURCHASE -->
<h2>One-time Purchase</h2>
<div class="card">
  <label>Amount (&#8377;):<input id="amountInput" type="text" value="500" /></label>
  <button onclick="getQuote()">Get Quote</button>
  <div id="quoteResult"></div>
</div>

<!-- SIP -->
<h2>Create a SIP</h2>
<div class="card">
  <label>Amount (&#8377;):<input id="sipAmount" type="text" value="500" /></label>
  <label>Frequency:
    <select id="sipFreq">
      <option value="daily">Daily</option>
      <option value="weekly">Weekly</option>
      <option value="monthly" selected>Monthly</option>
    </select>
  </label>
  <label>Start date:<input id="sipStart" type="date" /></label>
  <button onclick="createSip()">Create SIP</button>
</div>

<h2>My SIPs</h2>
<button onclick="loadSips()">Refresh SIPs</button>
<div id="sipList"></div>

<!-- LEDGER -->
<h2>Ledger</h2>
<button onclick="loadLedger()">Refresh Ledger</button>
<div id="ledgerResult"></div>

<script>
function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const r = Math.random() * 16 | 0;
    return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
  });
}
function userId() { return document.getElementById('userSelect').value; }
function setStatus(msg, err) {
  const el = document.getElementById('status');
  el.textContent = msg; el.className = err ? 'err' : 'ok';
}
function demoStatus(msg, err) {
  const el = document.getElementById('demoStatus');
  el.textContent = msg; el.className = err ? 'err' : 'ok';
}

let currentQuote = null;
let isFirstTurn = true;

function onUserChange() {
  currentQuote = null;
  isFirstTurn = true;
  document.getElementById('quoteResult').innerHTML = '';
  setStatus('');
  loadSips(); loadLedger();
}

async function loadDemoDate() {
  const r = await fetch('/demo/date');
  const d = await r.json();
  document.getElementById('demoDate').textContent = d.date;
  document.getElementById('sipStart').value = d.date;
}

async function advanceDay() {
  demoStatus('Advancing...');
  const r = await fetch('/demo/advance-day', { method: 'POST' });
  const d = await r.json();
  document.getElementById('demoDate').textContent = d.new_date;
  document.getElementById('sipStart').value = d.new_date;
  const n = d.instalments_run.length;
  demoStatus(n > 0 ? 'Day advanced. ' + n + ' instalment(s) ran.' : 'Day advanced. No instalments due.');
  loadSips(); loadLedger();
}

function setPriceNote() {
  const val = document.getElementById('priceSwitch').value;
  demoStatus(val === '1'
    ? 'Restart server with PRICE_SOURCE_DOWN=1 to simulate failure.'
    : 'Remove PRICE_SOURCE_DOWN to restore prices.');
}

// ---- CHAT ----
function appendMsg(text, role, tag) {
  const win = document.getElementById('chatWindow');
  const div = document.createElement('div');
  div.className = 'msg ' + role;
  const span = document.createElement('span');
  span.textContent = text;
  div.appendChild(span);
  if (tag) {
    const t = document.createElement('span');
    t.className = 'intent-tag';
    t.textContent = '[' + tag + ']';
    div.appendChild(t);
  }
  win.appendChild(div);
  win.scrollTop = win.scrollHeight;
}

async function sendChat() {
  const input = document.getElementById('chatInput');
  const msg = input.value.trim();
  if (!msg) return;
  input.value = '';
  appendMsg(msg, 'user');

  try {
    const res = await fetch('/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        user_id: userId(),
        message: msg,
        quote_id: currentQuote ? currentQuote.quote_id : null,
        sip_id: null,
        is_first_message: isFirstTurn,
      }),
    });
    const data = await res.json();
    if (!res.ok) { appendMsg('Error: ' + (data.detail || 'unknown'), 'bot'); return; }
    isFirstTurn = false;

    const tag = data.intent + ' (' + data.source + ')';
    appendMsg(data.reply, 'bot', tag);

    if (data.action === 'show_quote' && data.quote) {
      currentQuote = data.quote;
      renderQuoteCard(data.quote);
    } else if (data.action === 'purchase_done') {
      currentQuote = null;
      document.getElementById('quoteResult').innerHTML = '';
      loadLedger();
    } else if (data.action === 'sip_done' || data.action === 'show_sip_list') {
      loadSips();
    }
  } catch (e) { appendMsg('Network error: ' + e, 'bot'); }
}

// ---- DIRECT QUOTE ----
async function getQuote() {
  const amount = document.getElementById('amountInput').value.trim();
  setStatus('Fetching quote...');
  try {
    const res = await fetch('/quotes', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: userId(), amount_inr: amount, quote_key: uuid() }),
    });
    const data = await res.json();
    if (!res.ok) { setStatus(data.detail, true); return; }
    currentQuote = data;
    renderQuoteCard(data);
    setStatus('Quote ready.');
  } catch (e) { setStatus('Network error: ' + e, true); }
}

function renderQuoteCard(q) {
  document.getElementById('quoteResult').innerHTML =
    '<div class="card"><p><b>Amount:</b> &#8377;' + q.amount_inr +
    ' &nbsp;|&nbsp; <b>Gold:</b> ' + q.grams + ' g' +
    ' &nbsp;|&nbsp; <b>GST:</b> &#8377;' + q.gst_inr +
    ' &nbsp;|&nbsp; <b>Price:</b> &#8377;' + q.price_per_gram + '/g</p>' +
    '<button onclick="confirmPurchase()">&#10004; Confirm</button>' +
    '<button onclick="cancelQuote()">&#10008; Cancel</button></div>';
}

function cancelQuote() {
  currentQuote = null;
  document.getElementById('quoteResult').innerHTML = '';
  setStatus('Quote cancelled.');
}

async function confirmPurchase() {
  if (!currentQuote) { setStatus('No active quote.', true); return; }
  setStatus('Confirming...');
  try {
    const res = await fetch('/purchases', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: userId(), quote_id: currentQuote.quote_id, purchase_key: uuid() }),
    });
    const data = await res.json();
    if (!res.ok) { setStatus(data.detail, true); return; }
    setStatus('Confirmed — ' + data.grams + ' g added to ledger.');
    currentQuote = null;
    document.getElementById('quoteResult').innerHTML = '';
    loadLedger();
  } catch (e) { setStatus('Network error: ' + e, true); }
}

// ---- SIP ----
async function createSip() {
  const payload = {
    user_id: userId(),
    amount_inr: document.getElementById('sipAmount').value.trim(),
    frequency: document.getElementById('sipFreq').value,
    start_date: document.getElementById('sipStart').value,
    sip_key: uuid(),
  };
  setStatus('Creating SIP...');
  try {
    const res = await fetch('/sips', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) { setStatus(data.detail, true); return; }
    setStatus('SIP created — ' + data.frequency + ' x ₹' + data.amount_inr + ', first due ' + data.next_due + '.');
    loadSips();
  } catch (e) { setStatus('Network error: ' + e, true); }
}

async function loadSips() {
  try {
    const res = await fetch('/sips?user_id=' + encodeURIComponent(userId()));
    const data = await res.json();
    if (!res.ok) { document.getElementById('sipList').innerHTML = '<p class="err">Error.</p>'; return; }
    if (!data.length) { document.getElementById('sipList').innerHTML = '<p>No SIPs yet.</p>'; return; }
    const rows = data.map(s =>
      '<tr><td>' + s.sip_id + '</td><td>&#8377;' + s.amount_inr + '</td><td>' + s.frequency +
      '</td><td>' + s.next_due + '</td><td><span class="tag-' + s.status + '">' + s.status + '</span></td><td>' +
      (s.status === 'active' ? '<button onclick="sipAction(' + s.sip_id + ',\\'pause\\')">Pause</button>' : '') +
      (s.status !== 'cancelled' ? '<button onclick="sipAction(' + s.sip_id + ',\\'cancel\\')">Cancel</button>' : '') +
      '</td></tr>'
    ).join('');
    document.getElementById('sipList').innerHTML =
      '<table><thead><tr><th>#</th><th>Amount</th><th>Freq</th><th>Next due</th><th>Status</th><th>Actions</th></tr></thead><tbody>' +
      rows + '</tbody></table>';
  } catch (e) { document.getElementById('sipList').innerHTML = '<p class="err">Network error.</p>'; }
}

async function sipAction(id, action) {
  setStatus(action + 'ing SIP ' + id + '...');
  try {
    const res = await fetch('/sips/' + id + '/' + action + '?user_id=' + encodeURIComponent(userId()), { method: 'POST' });
    const data = await res.json();
    if (!res.ok) { setStatus(data.detail, true); return; }
    setStatus('SIP ' + id + ' is now ' + data.status + '.');
    loadSips();
  } catch (e) { setStatus('Network error: ' + e, true); }
}

// ---- LEDGER ----
async function loadLedger() {
  try {
    const res = await fetch('/ledger?user_id=' + encodeURIComponent(userId()));
    const data = await res.json();
    if (!data.entries.length) {
      document.getElementById('ledgerResult').innerHTML = '<p>No purchases yet.</p>'; return;
    }
    const rows = data.entries.map(e =>
      '<tr><td>' + e.purchased_at.replace('T', ' ').replace('Z', '') +
      '</td><td>&#8377;' + e.amount_inr +
      '</td><td>&#8377;' + e.gold_value_inr +
      '</td><td>&#8377;' + e.gst_inr +
      '</td><td>' + e.grams + ' g</td><td>&#8377;' + e.price_per_gram + '/g</td></tr>'
    ).join('');
    document.getElementById('ledgerResult').innerHTML =
      '<table><thead><tr><th>Date</th><th>Amount</th><th>Gold value</th><th>GST</th><th>Grams</th><th>Price</th></tr></thead><tbody>' +
      rows +
      '</tbody><tfoot><tr><td><b>Total</b></td><td><b>&#8377;' + data.total_amount_inr +
      '</b></td><td colspan="2"></td><td><b>' + data.total_grams + ' g</b></td><td></td></tr></tfoot></table>';
  } catch (e) { document.getElementById('ledgerResult').innerHTML = '<p class="err">Network error.</p>'; }
}

loadDemoDate(); loadSips(); loadLedger();
</script>
</body>
</html>
"""
