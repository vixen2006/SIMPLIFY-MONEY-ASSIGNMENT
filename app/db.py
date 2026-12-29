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
        """)
        await conn.commit()
