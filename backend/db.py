"""SQLite connection and transaction helpers using aiosqlite."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


async def get_connection(db_path: str | Path) -> aiosqlite.Connection:
    """Open an aiosqlite connection configured for WAL mode and explicit transactions."""
    db = await aiosqlite.connect(str(db_path), isolation_level=None)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA foreign_keys=ON;")
    return db


async def init_schema(db: aiosqlite.Connection) -> None:
    """Apply the SQLite schema from schema.sql to an open connection."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    await db.executescript(schema_sql)
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA foreign_keys=ON;")


async def init_db(db_path: str | Path) -> aiosqlite.Connection:
    """Open a database connection and initialize the schema."""
    db = await get_connection(db_path)
    await init_schema(db)
    return db


@asynccontextmanager
async def begin_immediate(db: aiosqlite.Connection) -> AsyncIterator[None]:
    """Execute a block inside an explicit BEGIN IMMEDIATE transaction."""
    await db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        await db.rollback()
        raise
    else:
        await db.commit()
