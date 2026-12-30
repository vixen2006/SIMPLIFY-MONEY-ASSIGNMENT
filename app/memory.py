"""
Chat memory — per-user conversation history and pending action.

Both live in SQLite (same database file as quotes and SIPs) so the bot can
remember a conversation across restarts. Every query filters on user_id, so
one user can never read or change another user's history or pending action.

Tables
------
chat_messages
    One row per user/assistant message. History is read back in normal
    chronological order (oldest first) — the newest message is last.

pending_actions
    At most one pending action per user (user_id is the primary key).
    kind        : 'buy' | 'sip'
    amount      : rupee string as typed by the user, or None
    frequency   : 'daily' | 'weekly' | 'monthly', or None
    start_date  : 'YYYY-MM-DD', or None (meaning today when the SIP runs)
    quote_id    : latest quote for a pending buy (None if none / error)
    status      : 'collecting' — details still missing
                  'quoted'     — buy quote ready, awaiting "yes"
                  'confirm'    — SIP details complete, awaiting "yes"
                  'error'      — last attempt failed; details kept for retry

Pending state is stored separately from the chat transcript so the bot never
has to guess the current amount/quote by re-reading old messages.
"""

from typing import Optional

from app.db import get_db

HISTORY_EXCHANGES = 5


def _row_to_pending(row) -> Optional[dict]:
    if row is None:
        return None
    return {
        "kind": row["kind"],
        "amount": row["amount"],
        "frequency": row["frequency"],
        "start_date": row["start_date"],
        "quote_id": row["quote_id"],
        "status": row["status"],
    }


async def add_message(user_id: str, role: str, content: str) -> None:
    """Append one message to this user's chat history."""
    if not content:
        return
    async with get_db() as conn:
        await conn.execute(
            "INSERT INTO chat_messages (user_id, role, content) VALUES (?, ?, ?)",
            (user_id, role, content[:4000]),
        )
        await conn.commit()


async def get_history(
    user_id: str, limit_exchanges: int = HISTORY_EXCHANGES
) -> list[dict]:
    """
    Return the last `limit_exchanges` exchanges for this user, oldest first.

    One exchange is one user message + one assistant reply, so the query
    takes the newest 2 * limit_exchanges messages and then puts them back in
    normal chronological order.
    """
    limit = max(1, int(limit_exchanges)) * 2
    async with get_db() as conn:
        rows = await conn.execute_fetchall(
            """
            SELECT id, role, content FROM (
                SELECT id, role, content
                FROM chat_messages
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
            )
            ORDER BY id ASC
            """,
            (user_id, limit),
        )
    return [{"role": row["role"], "content": row["content"]} for row in rows]


async def get_pending(user_id: str) -> Optional[dict]:
    """Return this user's pending action, or None."""
    async with get_db() as conn:
        rows = await conn.execute_fetchall(
            "SELECT * FROM pending_actions WHERE user_id = ?", (user_id,)
        )
    return _row_to_pending(rows[0]) if rows else None


async def save_pending(
    user_id: str,
    kind: str,
    amount: Optional[str] = None,
    frequency: Optional[str] = None,
    start_date: Optional[str] = None,
    quote_id: Optional[int] = None,
    status: str = "collecting",
) -> None:
    """Create or replace this user's single pending action."""
    async with get_db() as conn:
        await conn.execute(
            """
            INSERT INTO pending_actions
                (user_id, kind, amount, frequency, start_date, quote_id,
                 status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?,
                    strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            ON CONFLICT(user_id) DO UPDATE SET
                kind       = excluded.kind,
                amount     = excluded.amount,
                frequency  = excluded.frequency,
                start_date = excluded.start_date,
                quote_id   = excluded.quote_id,
                status     = excluded.status,
                updated_at = excluded.updated_at
            """,
            (user_id, kind, amount, frequency, start_date, quote_id, status),
        )
        await conn.commit()


async def clear_pending(user_id: str) -> bool:
    """Delete this user's pending action. Returns True if one existed."""
    async with get_db() as conn:
        cursor = await conn.execute(
            "DELETE FROM pending_actions WHERE user_id = ?", (user_id,)
        )
        await conn.commit()
        return cursor.rowcount > 0
