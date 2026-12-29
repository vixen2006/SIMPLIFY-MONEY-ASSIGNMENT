"""
FastAPI application entry point.

Routes
------
GET  /              → plain HTML demo page
POST /quotes        → create (or retrieve) a price quote
POST /purchases     → confirm a quote and record the purchase
GET  /ledger        → list all purchases for a user

All monetary values travel as strings to avoid JSON float conversion.
"""

import logging
import logging.config
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from app.db import create_tables
from app.models import (
    ErrorResponse,
    LedgerResponse,
    PurchaseRequest,
    PurchaseResponse,
    QuoteRequest,
    QuoteResponse,
)
from app.money import GoldCalculationError
from app.purchases import confirm_purchase, create_quote, get_ledger

# ---------------------------------------------------------------------------
# Logging — structured lines make per-user grep easy
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("goldbot.main")


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_tables()
    logger.info("startup: tables ready")
    yield
    logger.info("shutdown")


app = FastAPI(title="Gold Bot", version="0.2.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.post(
    "/quotes",
    response_model=QuoteResponse,
    responses={400: {"model": ErrorResponse}},
)
async def post_quote(req: QuoteRequest):
    """Calculate and persist a gold price quote."""
    try:
        return await create_quote(req.user_id, req.amount_inr, req.quote_key)
    except GoldCalculationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post(
    "/purchases",
    response_model=PurchaseResponse,
    responses={400: {"model": ErrorResponse}},
)
async def post_purchase(req: PurchaseRequest):
    """Confirm a quote and record the purchase against the user's ledger."""
    try:
        return await confirm_purchase(req.user_id, req.quote_id, req.purchase_key)
    except GoldCalculationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get(
    "/ledger",
    response_model=LedgerResponse,
    responses={400: {"model": ErrorResponse}},
)
async def get_user_ledger(user_id: str = Query(..., min_length=1, max_length=64)):
    """Return the full purchase history for a user."""
    return await get_ledger(user_id)


# ---------------------------------------------------------------------------
# Demo HTML page (testing only — no frameworks, no external assets)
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
  body { font-family: sans-serif; max-width: 700px; margin: 40px auto; padding: 0 16px; }
  h2 { margin-top: 32px; }
  input, select { padding: 6px; margin: 4px 0; width: 100%; box-sizing: border-box; }
  button { padding: 8px 16px; margin: 4px 2px; cursor: pointer; }
  .card { border: 1px solid #ccc; border-radius: 6px; padding: 16px; margin: 12px 0; }
  .card p { margin: 4px 0; }
  .error { color: #c00; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; }
  th, td { border: 1px solid #ddd; padding: 6px 10px; text-align: left; font-size: 0.9em; }
  th { background: #f5f5f5; }
  #status { color: #080; margin: 8px 0; }
</style>
</head>
<body>

<h1>Gold Bot — Demo</h1>

<!-- User selector -->
<label><b>Demo user:</b>
  <select id="userSelect" onchange="clearState()">
    <option value="alice">alice</option>
    <option value="bob">bob</option>
    <option value="carol">carol</option>
  </select>
</label>

<p id="status"></p>

<!-- Quote form -->
<h2>Get a Quote</h2>
<div class="card">
  <label>Amount (₹):<input id="amountInput" type="text" value="500" /></label>
  <button onclick="getQuote()">Get Quote</button>
  <div id="quoteResult"></div>
</div>

<!-- Ledger -->
<h2>Ledger</h2>
<button onclick="loadLedger()">Refresh Ledger</button>
<div id="ledgerResult"></div>

<script>
// Generate a random key each page load; regenerated per action below.
function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const r = Math.random() * 16 | 0;
    return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
  });
}

function userId() { return document.getElementById('userSelect').value; }
function status(msg, err) {
  const el = document.getElementById('status');
  el.textContent = msg;
  el.className = err ? 'error' : '';
}

let currentQuote = null;

function clearState() {
  currentQuote = null;
  document.getElementById('quoteResult').innerHTML = '';
  document.getElementById('ledgerResult').innerHTML = '';
  status('');
}

async function getQuote() {
  const amount = document.getElementById('amountInput').value.trim();
  const quoteKey = uuid();
  status('Fetching quote…');
  try {
    const res = await fetch('/quotes', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ user_id: userId(), amount_inr: amount, quote_key: quoteKey })
    });
    const data = await res.json();
    if (!res.ok) { status(data.detail, true); return; }
    currentQuote = data;
    renderQuoteCard(data);
    status('Quote ready.');
  } catch(e) { status('Network error: ' + e, true); }
}

function renderQuoteCard(q) {
  document.getElementById('quoteResult').innerHTML = `
    <div class="card">
      <p><b>Amount:</b> ₹${q.amount_inr}</p>
      <p><b>Gold value (ex-GST):</b> ₹${q.gold_value_inr}</p>
      <p><b>GST (3%):</b> ₹${q.gst_inr}</p>
      <p><b>Gold:</b> ${q.grams} g</p>
      <p><b>Price used:</b> ₹${q.price_per_gram}/g</p>
      <button onclick="confirmPurchase()">✔ Confirm Purchase</button>
      <button onclick="clearState()">✘ Cancel</button>
    </div>`;
}

async function confirmPurchase() {
  if (!currentQuote) { status('No active quote.', true); return; }
  const purchaseKey = uuid();
  status('Confirming…');
  try {
    const res = await fetch('/purchases', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        user_id: userId(),
        quote_id: currentQuote.quote_id,
        purchase_key: purchaseKey
      })
    });
    const data = await res.json();
    if (!res.ok) { status(data.detail, true); return; }
    status(`Purchase confirmed — ${data.grams} g added to your ledger.`);
    clearState();
    loadLedger();
  } catch(e) { status('Network error: ' + e, true); }
}

async function loadLedger() {
  status('Loading ledger…');
  try {
    const res = await fetch('/ledger?user_id=' + encodeURIComponent(userId()));
    const data = await res.json();
    if (!res.ok) { status(data.detail, true); return; }
    renderLedger(data);
    status('');
  } catch(e) { status('Network error: ' + e, true); }
}

function renderLedger(data) {
  if (data.entries.length === 0) {
    document.getElementById('ledgerResult').innerHTML = '<p>No purchases yet.</p>';
    return;
  }
  const rows = data.entries.map(e => `
    <tr>
      <td>${e.purchased_at.replace('T',' ').replace('Z','')}</td>
      <td>₹${e.amount_inr}</td>
      <td>₹${e.gold_value_inr}</td>
      <td>₹${e.gst_inr}</td>
      <td>${e.grams} g</td>
      <td>₹${e.price_per_gram}/g</td>
    </tr>`).join('');
  document.getElementById('ledgerResult').innerHTML = `
    <table>
      <thead><tr>
        <th>Date</th><th>Amount</th><th>Gold value</th>
        <th>GST</th><th>Grams</th><th>Price</th>
      </tr></thead>
      <tbody>${rows}</tbody>
      <tfoot><tr>
        <td><b>Total</b></td>
        <td><b>₹${data.total_amount_inr}</b></td>
        <td colspan="2"></td>
        <td><b>${data.total_grams} g</b></td>
        <td></td>
      </tr></tfoot>
    </table>`;
}

// Load ledger on page open
loadLedger();
</script>
</body>
</html>
"""
