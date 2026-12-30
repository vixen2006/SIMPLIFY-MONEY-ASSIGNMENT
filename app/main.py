"""
FastAPI application entry point.

Routes
------
GET  /                    -> Penny app UI (static/index.html)
GET  /static/*            -> CSS, JavaScript and optional Penny images
POST /chat                -> chat endpoint (intent detection + action)
GET  /chat/history        -> a user's saved chat history and pending action
GET  /price               -> current 24K (99.9%) gold price per gram
POST /quotes              -> create (or retrieve) a price quote
POST /purchases           -> confirm a quote and record the purchase
GET  /ledger              -> list all purchases for a user
POST /sips                -> create a SIP
GET  /sips                -> list SIPs for a user
POST /sips/{id}/pause     -> pause an active SIP
POST /sips/{id}/cancel    -> cancel an active or paused SIP
POST /demo/advance-day    -> (demo only) advance the clock by one day and run due instalments
GET  /demo/date           -> current demo clock date
GET  /demo/price-source   -> current demo price-source state
POST /demo/price-source   -> (demo only) toggle price failure at runtime (no restart)

All monetary values travel as strings to avoid JSON float conversion.
"""

import datetime
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.chat import handle_chat
from app.clock import advance_fake_day, set_fake_today, today
from app.db import create_tables
from app.memory import get_history, get_pending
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
from app.prices import PriceSourceError, get_price, is_price_down, set_price_down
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

_STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------

@app.get("/chat/history")
async def get_chat_history(user_id: str = Query(..., min_length=1, max_length=64)):
    """Return this user's saved chat messages (oldest first) and pending action."""
    messages = await get_history(user_id, limit_exchanges=50)
    pending = await get_pending(user_id)
    return {"user_id": user_id, "messages": messages, "pending": pending}


@app.get("/price")
async def get_current_price():
    """Current 24K (99.9%) gold price per gram; 503 while the price source is down."""
    try:
        price = get_price()
    except PriceSourceError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"price_per_gram": str(price), "purity": "24K (99.9%)"}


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
    except PriceSourceError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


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


@app.get("/demo/price-source")
async def get_demo_price_source():
    return {"price_source_down": is_price_down()}


@app.post("/demo/price-source")
async def post_demo_price_source(down: bool = Query(...)):
    set_price_down(down)
    return {"price_source_down": is_price_down()}


# ---------------------------------------------------------------------------
# Demo HTML page
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def demo_page():
    return FileResponse(_STATIC_DIR / "index.html", media_type="text/html")
