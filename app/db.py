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
                sip_key       TEXT    NOT NULL,   -- client idempotency key (unique per user)
                user_id       TEXT    NOT NULL,
                amount_inr    TEXT    NOT NULL,
                frequency     TEXT    NOT NULL CHECK(frequency IN ('daily','weekly','monthly')),
                start_date    TEXT    NOT NULL,          -- YYYY-MM-DD
                next_due      TEXT    NOT NULL,          -- YYYY-MM-DD
                status        TEXT    NOT NULL DEFAULT 'active'
                                       CHECK(status IN ('active','paused','cancelled')),
                created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                UNIQUE(user_id, sip_key)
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

            CREATE TABLE IF NOT EXISTS chat_messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    TEXT NOT NULL,
                role       TEXT NOT NULL CHECK(role IN ('user','assistant')),
                content    TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );

            CREATE INDEX IF NOT EXISTS idx_chat_messages_user
                ON chat_messages(user_id, id);

            -- At most one pending action per user. Separate from chat history so
            -- the LLM never has to infer the pending state from raw messages.
            CREATE TABLE IF NOT EXISTS pending_actions (
                user_id    TEXT PRIMARY KEY,
                kind       TEXT NOT NULL CHECK(kind IN ('buy','sip')),
                amount     TEXT,
                frequency  TEXT,
                start_date TEXT,
                quote_id   INTEGER,
                status     TEXT NOT NULL DEFAULT 'collecting',
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );
        """)
        await _migrate_sips_unique_key(conn)
        await conn.commit()


async def _migrate_sips_unique_key(conn) -> None:
    """
    Older databases declared sips.sip_key as globally UNIQUE, which stopped
    two users from ever using the same idempotency key. Rebuild the table
    once with UNIQUE(user_id, sip_key) instead, preserving all rows and ids
    (sip_instalments rows keep referencing the same sips.id values).

    Safe to call on every startup: a database that already has the per-user
    constraint is left untouched.
    """
    indexes = await conn.execute_fetchall("PRAGMA index_list(sips)")
    needs_rebuild = False
    for idx in indexes:
        if idx["unique"] != 1:
            continue
        cols = await conn.execute_fetchall(
            f"PRAGMA index_info('{idx['name']}')"
        )
        names = [c["name"] for c in cols]
        # The old schema's autoindex covers only sip_key.
        if names == ["sip_key"]:
            needs_rebuild = True
            break
    if not needs_rebuild:
        return

    await conn.execute("PRAGMA foreign_keys=OFF")
    try:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await conn.execute("""
                CREATE TABLE sips_new (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    sip_key       TEXT    NOT NULL,
                    user_id       TEXT    NOT NULL,
                    amount_inr    TEXT    NOT NULL,
                    frequency     TEXT    NOT NULL CHECK(frequency IN ('daily','weekly','monthly')),
                    start_date    TEXT    NOT NULL,
                    next_due      TEXT    NOT NULL,
                    status        TEXT    NOT NULL DEFAULT 'active'
                                           CHECK(status IN ('active','paused','cancelled')),
                    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    UNIQUE(user_id, sip_key)
                )
            """)
            await conn.execute("""
                INSERT INTO sips_new
                    (id, sip_key, user_id, amount_inr, frequency, start_date,
                     next_due, status, created_at)
                SELECT id, sip_key, user_id, amount_inr, frequency, start_date,
                       next_due, status, created_at
                FROM sips
            """)
            await conn.execute("DROP TABLE sips")
            await conn.execute("ALTER TABLE sips_new RENAME TO sips")
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sips_user ON sips(user_id)"
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
    finally:
        await conn.execute("PRAGMA foreign_keys=ON")
