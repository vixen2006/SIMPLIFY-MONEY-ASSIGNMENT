"""
Database setup and connection helper.

Uses SQLite via aiosqlite (async). The database file is created automatically
on first run. All schema changes go through create_tables(); there is no
migration framework at this stage — if you add a column, drop and recreate
the file in development.

Tables
------
quotes
    One row per price quote issued. A quote can only be confirmed once
    (confirmed_at is set when it is used). This is the primary idempotency
    guard against double purchases.

purchases
    One row per completed purchase. Each row references the quote that
    created it. user_id keeps purchases isolated between users.

sips
    One row per SIP. Tracks frequency, amount, current status, and the
    next due date. Status: active | paused | cancelled.

sip_instalments
    One row per instalment attempt. Status: completed | skipped | pending.
    The (sip_id, due_date) pair is UNIQUE — idempotency guard so the
    scheduler never creates two instalments for the same SIP on the same day.

The quote_key column on quotes is a client-supplied idempotency key (UUID).
If the same key arrives twice, the second request gets the existing quote
back without creating a new row.
"""

import aiosqlite
import contextlib
import os

DB_PATH = os.getenv("DB_PATH", "gold.db")


@contextlib.asynccontextmanager
async def get_db():
    """Open a connection with row_factory set to Row (dict-like access)."""
    conn = await aiosqlite.connect(DB_PATH)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        await conn.close()


async def create_tables() -> None:
    """Create all tables if they do not already exist. Safe to call on every startup."""
    async with get_db() as conn:
        await conn.executescript("""
            CREATE TABLE IF NOT EXISTS quotes (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                quote_key     TEXT    NOT NULL UNIQUE,   -- client idempotency key
                user_id       TEXT    NOT NULL,
                amount_inr    TEXT    NOT NULL,          -- stored as TEXT to preserve Decimal
                gold_value_inr TEXT   NOT NULL,
                gst_inr       TEXT    NOT NULL,
                grams         TEXT    NOT NULL,
                price_per_gram TEXT   NOT NULL,
                created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                confirmed_at  TEXT    DEFAULT NULL       -- set when purchase is confirmed
            );

            CREATE TABLE IF NOT EXISTS purchases (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_key  TEXT    NOT NULL UNIQUE,   -- client idempotency key
                user_id       TEXT    NOT NULL,
                quote_id      INTEGER NOT NULL REFERENCES quotes(id),
                amount_inr    TEXT    NOT NULL,
                gold_value_inr TEXT   NOT NULL,
                gst_inr       TEXT    NOT NULL,
                grams         TEXT    NOT NULL,
                price_per_gram TEXT   NOT NULL,
                purchased_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );

            CREATE INDEX IF NOT EXISTS idx_purchases_user
                ON purchases(user_id);

            CREATE INDEX IF NOT EXISTS idx_quotes_user
                ON quotes(user_id);

            CREATE TABLE IF NOT EXISTS sips (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                sip_key       TEXT    NOT NULL UNIQUE,   -- client idempotency key
                user_id       TEXT    NOT NULL,
                amount_inr    TEXT    NOT NULL,
                frequency     TEXT    NOT NULL CHECK(frequency IN ('daily','weekly','monthly')),
                start_date    TEXT    NOT NULL,          -- YYYY-MM-DD
                next_due      TEXT    NOT NULL,          -- YYYY-MM-DD
                status        TEXT    NOT NULL DEFAULT 'active'
                                       CHECK(status IN ('active','paused','cancelled')),
                created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );

            CREATE INDEX IF NOT EXISTS idx_sips_user
                ON sips(user_id);

            CREATE TABLE IF NOT EXISTS sip_instalments (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                sip_id        INTEGER NOT NULL REFERENCES sips(id),
                user_id       TEXT    NOT NULL,
                due_date      TEXT    NOT NULL,          -- YYYY-MM-DD
                status        TEXT    NOT NULL CHECK(status IN ('completed','skipped','pending')),
                amount_inr    TEXT,                      -- NULL for skipped
                grams         TEXT,                      -- NULL for skipped
                price_per_gram TEXT,                     -- NULL for skipped/pending
                note          TEXT,                      -- reason for skip/pending
                executed_at   TEXT,                      -- NULL until completed
                UNIQUE(sip_id, due_date)                 -- one instalment per SIP per day
            );

            CREATE INDEX IF NOT EXISTS idx_instalments_sip
                ON sip_instalments(sip_id);

            CREATE INDEX IF NOT EXISTS idx_instalments_user
                ON sip_instalments(user_id);
        """)
        await conn.commit()
