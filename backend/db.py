"""SQLite connection and transaction helpers using aiosqlite."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
import weakref

import aiosqlite

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
_DB_LOCKS: weakref.WeakKeyDictionary[aiosqlite.Connection, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_tx_lock(db: aiosqlite.Connection) -> asyncio.Lock:
    lock = _DB_LOCKS.get(db)
    if lock is None:
        lock = asyncio.Lock()
        _DB_LOCKS[db] = lock
    return lock


async def get_connection(db_path: str | Path) -> aiosqlite.Connection:
    """Open an aiosqlite connection configured for WAL mode and explicit transactions."""
    db = await aiosqlite.connect(str(db_path), isolation_level=None)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA foreign_keys=ON;")
    await db.execute("PRAGMA busy_timeout = 5000;")
    return db


async def init_schema(db: aiosqlite.Connection) -> None:
    """Apply the SQLite schema from schema.sql to an open connection."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    await db.executescript(schema_sql)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS trip_verifications (
            trip_id TEXT PRIMARY KEY REFERENCES trips(trip_id),
            code_salt TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            payment_id TEXT PRIMARY KEY,
            trip_id TEXT NOT NULL,
            hold_id TEXT NOT NULL,
            amount_paise INTEGER NOT NULL,
            payment_method TEXT NOT NULL,
            status TEXT NOT NULL,
            idempotency_key TEXT UNIQUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (trip_id) REFERENCES trips(trip_id)
        );
        """
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS receipt_outbox (
            outbox_id TEXT PRIMARY KEY,
            trip_id TEXT NOT NULL,
            booking_id TEXT NOT NULL,
            recipient_email TEXT NOT NULL,
            ics_payload TEXT NOT NULL,
            receipt_text TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('PENDING', 'SENT', 'RENDERED_IN_SESSION', 'FAILED')),
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(booking_id, recipient_email),
            FOREIGN KEY (trip_id) REFERENCES trips(trip_id)
        );
        """
    )
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA foreign_keys=ON;")


async def init_db(db_path: str | Path) -> aiosqlite.Connection:
    """Open a database connection and initialize the schema."""
    db = await get_connection(db_path)
    await init_schema(db)
    return db


async def reset_demo_data(db: aiosqlite.Connection) -> dict[str, Any]:
    """Wipe all demo trip data from SQLite and re-initialize the schema cleanly."""
    await db.executescript(
        """
        PRAGMA foreign_keys=OFF;
        DROP TABLE IF EXISTS receipt_outbox;
        DROP TABLE IF EXISTS payments;
        DROP TABLE IF EXISTS trip_verifications;
        DROP TABLE IF EXISTS category_budgets;
        DROP TABLE IF EXISTS email_receipts;
        DROP TABLE IF EXISTS item_participants;
        DROP TABLE IF EXISTS travelers;
        DROP TABLE IF EXISTS rejection_notes;
        DROP TABLE IF EXISTS ledger_entries;
        DROP TABLE IF EXISTS itinerary_items;
        DROP TABLE IF EXISTS trips;
        PRAGMA foreign_keys=ON;
        """
    )
    await init_schema(db)
    return {
        "status": "ok",
        "message": "All demo trip data cleared and database schema re-initialized.",
    }


@asynccontextmanager
async def begin_immediate(db: aiosqlite.Connection) -> AsyncIterator[None]:
    """Execute a block inside a serialized BEGIN IMMEDIATE transaction."""
    async with _get_tx_lock(db):
        await db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            await db.rollback()
            raise
        else:
            await db.commit()
