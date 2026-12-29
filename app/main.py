"""
FastAPI application entry point.

Routes
------
GET  /                    → plain HTML demo page
POST /quotes              → create (or retrieve) a price quote
POST /purchases           → confirm a quote and record the purchase
GET  /ledger              → list all purchases for a user
POST /sips                → create a SIP
GET  /sips                → list SIPs for a user
POST /sips/{id}/pause     → pause an active SIP
POST /sips/{id}/cancel    → cancel an active or paused SIP
POST /demo/advance-day    → (demo only) advance the clock by one day and run due instalments

All monetary values travel as strings to avoid JSON float conversion.
"""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from app.clock import advance_fake_day, set_fake_today, today
from app.db import create_tables
from app.models import (
    AdvanceDayResponse,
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
from app.sips import SipError, cancel_sip, create_sip, list_sips, pause_sip, run_all_due_instalments

import datetime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("goldbot.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_tables()
    # Seed the demo clock to today's real date so the demo starts coherently
    set_fake_today(datetime.date.today())
    logger.info("startup: tables ready, demo clock seeded to %s", today())
    yield
    logger.info("shutdown")


app = FastAPI(title="Gold Bot", version="0.3.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Purchase routes (unchanged)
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


@app.get("/ledger", response_model=LedgerResponse, responses={400: {"model": ErrorResponse}})
async def get_user_ledger(user_id: str = Query(..., min_length=1, max_length=64)):
    return await get_ledger(user_id)


# ---------------------------------------------------------------------------
# SIP routes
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
# Demo endpoint
# ---------------------------------------------------------------------------

@app.post("/demo/advance-day", response_model=AdvanceDayResponse)
async def advance_day():
    """
    Advance the demo clock by one day, then run all due SIP instalments.
    The scheduler runs as-of the new date, so a SIP due on that date fires.
    """
    new_date = advance_fake_day()
    instalments = await run_all_due_instalments(as_of=new_date)
    return AdvanceDayResponse(
        new_date=new_date.isoformat(),
        instalments_run=instalments,
    )


@app.get("/demo/date")
async def get_demo_date():
    """Return the current demo clock date."""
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
  .card { border: 1px solid #ccc; border-radius: 6px; padding: 16px; margin: 12px 0; background:#fafafa; }
  .card p { margin: 4px 0; }
  .ok  { color: #080; }
  .err { color: #c00; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size:0.88em; }
  th, td { border: 1px solid #ddd; padding: 5px 8px; text-align: left; }
  th { background: #f0f0f0; }
  .demo-bar { background:#fffbe6; border:1px solid #ffe58f; border-radius:6px;
              padding:12px 16px; margin-bottom:16px; }
  .demo-bar b { font-size:1.05em; }
  #demoDate { font-weight:bold; font-size:1.1em; }
  .tag-active    { color:#080; font-weight:bold; }
  .tag-paused    { color:#a60; font-weight:bold; }
  .tag-cancelled { color:#888; }
  .tag-completed { color:#080; }
  .tag-skipped   { color:#888; }
  .tag-pending   { color:#a60; }
</style>
</head>
<body>

<h1>Gold Bot — Demo</h1>

<!-- Demo control bar -->
<div class="demo-bar">
  <b>Demo controls</b><br>
  User:&nbsp;
  <select id="userSelect" onchange="onUserChange()" style="width:auto;display:inline-block;">
    <option value="alice">alice</option>
    <option value="bob">bob</option>
    <option value="carol">carol</option>
  </select>
  &nbsp;&nbsp;
  Demo date: <span id="demoDate">…</span>
  &nbsp;&nbsp;
  <button onclick="advanceDay()">▶ Advance one day</button>
  &nbsp;&nbsp;
  Price source:
  <select id="priceSwitch" onchange="setPriceSource()" style="width:auto;display:inline-block;">
    <option value="0">✔ OK</option>
    <option value="1">✘ Down</option>
  </select>
  <span id="demoStatus" style="margin-left:12px;"></span>
</div>

<p id="status" class="ok"></p>

<!-- One-time purchase -->
<h2>One-time Purchase</h2>
<div class="card">
  <label>Amount (₹):<input id="amountInput" type="text" value="500" /></label>
  <button onclick="getQuote()">Get Quote</button>
  <div id="quoteResult"></div>
</div>

<!-- SIP -->
<h2>Create a SIP</h2>
<div class="card">
  <label>Amount (₹):<input id="sipAmount" type="text" value="500" /></label>
  <label>Frequency:
    <select id="sipFreq">
      <option value="daily">Daily</option>
      <option value="weekly">Weekly</option>
      <option value="monthly" selected>Monthly</option>
    </select>
  </label>
  <label>Start date:<input id="sipStart" type="date" /></label>
  <button onclick="createSip()">Create SIP</button>
  <div id="sipCreateResult"></div>
</div>

<h2>My SIPs</h2>
<button onclick="loadSips()">Refresh SIPs</button>
<div id="sipList"></div>

<!-- Ledger -->
<h2>Ledger</h2>
<button onclick="loadLedger()">Refresh Ledger</button>
<div id="ledgerResult"></div>

<script>
function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const r = Math.random()*16|0;
    return (c==='x'?r:(r&0x3|0x8)).toString(16);
  });
}
function userId() { return document.getElementById('userSelect').value; }
function status(msg, err) {
  const el = document.getElementById('status');
  el.textContent = msg; el.className = err ? 'err' : 'ok';
}
function demoStatus(msg, err) {
  const el = document.getElementById('demoStatus');
  el.textContent = msg; el.className = err ? 'err' : 'ok';
}

let currentQuote = null;

function onUserChange() {
  currentQuote = null;
  document.getElementById('quoteResult').innerHTML = '';
  document.getElementById('sipCreateResult').innerHTML = '';
  status('');
  loadSips();
  loadLedger();
}

// --- Demo clock ---
async function loadDemoDate() {
  const r = await fetch('/demo/date');
  const d = await r.json();
  document.getElementById('demoDate').textContent = d.date;
  // Pre-fill SIP start date with demo date
  document.getElementById('sipStart').value = d.date;
}

async function advanceDay() {
  demoStatus('Advancing…');
  const r = await fetch('/demo/advance-day', {method:'POST'});
  const d = await r.json();
  document.getElementById('demoDate').textContent = d.new_date;
  document.getElementById('sipStart').value = d.new_date;
  const n = d.instalments_run.length;
  demoStatus(n > 0 ? `Day advanced. ${n} instalment(s) ran.` : 'Day advanced. No instalments due.');
  loadSips();
  loadLedger();
}

async function setPriceSource() {
  const val = document.getElementById('priceSwitch').value;
  // We set an env-equivalent by calling a small helper — but since we can't
  // set server env from JS, the user must restart with PRICE_SOURCE_DOWN=1.
  // The switch is a visual reminder only; the label updates accordingly.
  demoStatus(val==='1'
    ? 'Restart with PRICE_SOURCE_DOWN=1 to simulate failure.'
    : 'Remove PRICE_SOURCE_DOWN to restore prices.');
}

// --- Quote ---
async function getQuote() {
  const amount = document.getElementById('amountInput').value.trim();
  status('Fetching quote…');
  try {
    const res = await fetch('/quotes', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({user_id:userId(), amount_inr:amount, quote_key:uuid()})
    });
    const data = await res.json();
    if (!res.ok) { status(data.detail, true); return; }
    currentQuote = data;
    document.getElementById('quoteResult').innerHTML = `
      <div class="card">
        <p><b>Amount:</b> ₹${data.amount_inr} &nbsp;|&nbsp;
           <b>Gold:</b> ${data.grams} g &nbsp;|&nbsp;
           <b>GST:</b> ₹${data.gst_inr} &nbsp;|&nbsp;
           <b>Price:</b> ₹${data.price_per_gram}/g</p>
        <button onclick="confirmPurchase()">✔ Confirm</button>
        <button onclick="cancelQuote()">✘ Cancel</button>
      </div>`;
    status('Quote ready.');
  } catch(e) { status('Network error: '+e, true); }
}

function cancelQuote() {
  currentQuote = null;
  document.getElementById('quoteResult').innerHTML = '';
  status('Quote cancelled.');
}

async function confirmPurchase() {
  if (!currentQuote) { status('No active quote.', true); return; }
  status('Confirming…');
  try {
    const res = await fetch('/purchases', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({user_id:userId(), quote_id:currentQuote.quote_id, purchase_key:uuid()})
    });
    const data = await res.json();
    if (!res.ok) { status(data.detail, true); return; }
    status(`Confirmed — ${data.grams} g added to ledger.`);
    currentQuote = null;
    document.getElementById('quoteResult').innerHTML = '';
    loadLedger();
  } catch(e) { status('Network error: '+e, true); }
}

// --- SIP ---
async function createSip() {
  const payload = {
    user_id: userId(),
    amount_inr: document.getElementById('sipAmount').value.trim(),
    frequency: document.getElementById('sipFreq').value,
    start_date: document.getElementById('sipStart').value,
    sip_key: uuid(),
  };
  status('Creating SIP…');
  try {
    const res = await fetch('/sips', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (!res.ok) { status(data.detail, true); return; }
    status(`SIP created — ₹${data.amount_inr} ${data.frequency}, first due ${data.next_due}.`);
    document.getElementById('sipCreateResult').innerHTML = '';
    loadSips();
  } catch(e) { status('Network error: '+e, true); }
}

async function loadSips() {
  try {
    const res = await fetch('/sips?user_id='+encodeURIComponent(userId()));
    const data = await res.json();
    if (!res.ok) { document.getElementById('sipList').innerHTML='<p class="err">Error loading SIPs.</p>'; return; }
    renderSips(data);
  } catch(e) { document.getElementById('sipList').innerHTML='<p class="err">Network error.</p>'; }
}

function renderSips(sips) {
  if (!sips.length) {
    document.getElementById('sipList').innerHTML = '<p>No SIPs yet.</p>';
    return;
  }
  const rows = sips.map(s => `
    <tr>
      <td>${s.sip_id}</td>
      <td>₹${s.amount_inr}</td>
      <td>${s.frequency}</td>
      <td>${s.next_due}</td>
      <td><span class="tag-${s.status}">${s.status}</span></td>
      <td>
        ${s.status==='active'   ? `<button onclick="sipAction(${s.sip_id},'pause')">Pause</button>` : ''}
        ${s.status!=='cancelled'? `<button onclick="sipAction(${s.sip_id},'cancel')">Cancel</button>` : ''}
      </td>
    </tr>`).join('');
  document.getElementById('sipList').innerHTML = `
    <table>
      <thead><tr><th>#</th><th>Amount</th><th>Freq</th><th>Next due</th><th>Status</th><th>Actions</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

async function sipAction(id, action) {
  status(`${action}ing SIP ${id}…`);
  try {
    const res = await fetch(`/sips/${id}/${action}?user_id=`+encodeURIComponent(userId()), {method:'POST'});
    const data = await res.json();
    if (!res.ok) { status(data.detail, true); return; }
    status(`SIP ${id} is now ${data.status}.`);
    loadSips();
  } catch(e) { status('Network error: '+e, true); }
}

// --- Ledger ---
async function loadLedger() {
  try {
    const res = await fetch('/ledger?user_id='+encodeURIComponent(userId()));
    const data = await res.json();
    renderLedger(data);
  } catch(e) { document.getElementById('ledgerResult').innerHTML='<p class="err">Network error.</p>'; }
}

function renderLedger(data) {
  if (!data.entries.length) {
    document.getElementById('ledgerResult').innerHTML = '<p>No purchases yet.</p>';
    return;
  }
  const rows = data.entries.map(e => `
    <tr>
      <td>${e.purchased_at.replace('T',' ').replace('Z','')}</td>
      <td>₹${e.amount_inr}</td><td>₹${e.gold_value_inr}</td>
      <td>₹${e.gst_inr}</td><td>${e.grams} g</td><td>₹${e.price_per_gram}/g</td>
    </tr>`).join('');
  document.getElementById('ledgerResult').innerHTML = `
    <table>
      <thead><tr><th>Date</th><th>Amount</th><th>Gold value</th><th>GST</th><th>Grams</th><th>Price</th></tr></thead>
      <tbody>${rows}</tbody>
      <tfoot><tr><td><b>Total</b></td><td><b>₹${data.total_amount_inr}</b></td>
        <td colspan="2"></td><td><b>${data.total_grams} g</b></td><td></td></tr></tfoot>
    </table>`;
}

// Init
loadDemoDate();
loadSips();
loadLedger();
</script>
</body>
</html>
"""
