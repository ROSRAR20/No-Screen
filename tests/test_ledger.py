"""Async pytest suite for the append-only paisa ledger and Hamilton split."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import pytest_asyncio

from backend.db import init_db
from backend.ledger import (
    BudgetExceededError,
    HoldExpiredError,
    IdempotencyConflictError,
    StaleVersionError,
    cancel_item,
    commit_hold,
    create_trip,
    get_ledger_summary,
    hamilton_split,
    hold_item,
    initiate_payment,
    submit_oob_payment,
)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    """Create a temporary file-backed SQLite database (WAL mode enabled)."""
    db_file = tmp_path / "test_ledger.sqlite3"
    conn = await init_db(db_file)
    try:
        async with conn.execute("PRAGMA journal_mode;") as cursor:
            row = await cursor.fetchone()
            assert row[0].lower() == "wal"
        yield conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_full_lifecycle_and_cancel_fee(db):
    """Test create_trip -> hold_item -> commit_hold -> cancel_item with 10% fee."""
    budget = 3_500_000  # ₹35,000.00
    flight_price = 1_200_000  # ₹12,000.00

    trip_res = await create_trip(
        db,
        trip_id="trip-1",
        destination="Goa",
        budget_paise=budget,
        idempotency_key="init-1",
    )
    assert trip_res["itinerary_version"] == 1
    assert trip_res["ledger"]["available_paise"] == budget

    hold_res = await hold_item(
        db,
        trip_id="trip-1",
        item_id="item-flight-1",
        category="FLIGHT",
        title="BOM -> GOI Indigo",
        price_paise=flight_price,
        cancel_fee_bps=1000,  # 10%
        start_iso="2026-12-01T08:00:00+05:30",
        end_iso="2026-12-01T09:15:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-1",
        expected_version=1,
    )
    assert hold_res["item"]["status"] == "HELD"
    assert hold_res["itinerary_version"] == 2
    assert hold_res["ledger"]["active_holds_paise"] == flight_price
    assert hold_res["ledger"]["available_paise"] == budget - flight_price

    pay_intent = await initiate_payment(
        db,
        trip_id="trip-1",
        hold_id="item-flight-1",
        idempotency_key="pay-1",
    )
    assert pay_intent["success"] is True
    assert pay_intent["status"] == "AWAITING_PAYMENT"
    pay_res = await submit_oob_payment(
        db,
        pay_intent["payment_intent_id"],
        pin="1234",
        payment_method="UPI",
    )
    assert pay_res["status"] == "SUCCEEDED"
    assert pay_res["amount_paise"] == flight_price

    commit_res = await commit_hold(
        db,
        trip_id="trip-1",
        item_id="item-flight-1",
        idempotency_key="commit-1",
        expected_version=2,
    )
    assert commit_res["item"]["status"] == "CONFIRMED"
    assert commit_res["item"]["pnr"].startswith("HIPB-FLI-")
    assert commit_res["itinerary_version"] == 3
    assert commit_res["ledger"]["active_holds_paise"] == 0
    assert commit_res["ledger"]["net_committed_paise"] == flight_price
    assert commit_res["ledger"]["available_paise"] == budget - flight_price

    cancel_res = await cancel_item(
        db,
        trip_id="trip-1",
        item_id="item-flight-1",
        idempotency_key="cancel-1",
        expected_version=3,
    )
    expected_fee = 120_000  # 10% of 1,200,000
    assert cancel_res["item"]["status"] == "CANCELLED"
    assert cancel_res["itinerary_version"] == 4
    assert cancel_res["ledger"]["total_fees_paise"] == expected_fee
    assert cancel_res["ledger"]["net_committed_paise"] == expected_fee
    assert cancel_res["ledger"]["available_paise"] == budget - expected_fee

    async with db.execute(
        "SELECT entry_type, amount_paise FROM ledger_entries "
        "WHERE item_id = 'item-flight-1' ORDER BY entry_id ASC"
    ) as cursor:
        rows = [(r["entry_type"], r["amount_paise"]) for r in await cursor.fetchall()]

    assert rows == [
        ("HOLD", flight_price),
        ("HOLD_RELEASE", flight_price),
        ("BOOK_DEBIT", flight_price),
        ("CANCEL_REFUND", flight_price),
        ("CANCEL_FEE", expected_fee),
    ]


@pytest.mark.asyncio
async def test_ledger_entries_immutability_triggers(db):
    """Attempting UPDATE or DELETE on ledger_entries raises sqlite3.IntegrityError."""
    await create_trip(db, "trip-imm", "Jaipur", 1_000_000, "init-imm")

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        await db.execute("UPDATE ledger_entries SET amount_paise = 0 WHERE trip_id = 'trip-imm'")

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        await db.execute("DELETE FROM ledger_entries WHERE trip_id = 'trip-imm'")


@pytest.mark.asyncio
async def test_budget_ceiling_guard(db):
    """Holding an item above available_paise raises BudgetExceededError and leaves DB unchanged."""
    await create_trip(db, "trip-cap", "Kochi", 500_000, "init-cap")

    with pytest.raises(BudgetExceededError):
        await hold_item(
            db,
            trip_id="trip-cap",
            item_id="item-expensive",
            category="HOTEL",
            title="Luxury Resort",
            price_paise=500_001,
            cancel_fee_bps=0,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-too-much",
            expected_version=1,
        )

    summary = await get_ledger_summary(db, "trip-cap")
    assert summary["active_holds_paise"] == 0
    assert summary["available_paise"] == 500_000

    async with db.execute("SELECT COUNT(*) FROM itinerary_items WHERE trip_id = 'trip-cap'") as cur:
        assert (await cur.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_expired_hold_recovery(db):
    """Committing an expired hold transitions it to EXPIRED, releases hold, and raises HoldExpiredError."""
    await create_trip(db, "trip-exp", "Udaipur", 2_000_000, "init-exp")

    await hold_item(
        db,
        trip_id="trip-exp",
        item_id="item-exp",
        category="ACTIVITY",
        title="Boat Ride",
        price_paise=150_000,
        cancel_fee_bps=0,
        start_iso="2026-12-05T17:00:00+05:30",
        end_iso="2026-12-05T18:30:00+05:30",
        ttl_seconds=0,
        idempotency_key="hold-exp",
        expected_version=1,
    )

    with pytest.raises(HoldExpiredError):
        await commit_hold(
            db,
            trip_id="trip-exp",
            item_id="item-exp",
            idempotency_key="commit-exp",
            expected_version=2,
        )

    summary = await get_ledger_summary(db, "trip-exp")
    assert summary["active_holds_paise"] == 0
    assert summary["net_committed_paise"] == 0
    assert summary["available_paise"] == 2_000_000

    async with db.execute("SELECT status FROM itinerary_items WHERE item_id = 'item-exp'") as cur:
        assert (await cur.fetchone())["status"] == "EXPIRED"


@pytest.mark.asyncio
async def test_idempotency_and_stale_version_protection(db):
    """Duplicate idempotency_key returns existing read-back; stale expected_version raises StaleVersionError."""
    await create_trip(db, "trip-conc", "Manali", 2_500_000, "init-conc")

    first = await hold_item(
        db,
        trip_id="trip-conc",
        item_id="item-1",
        category="HOTEL",
        title="Mountain Inn",
        price_paise=400_000,
        cancel_fee_bps=500,
        start_iso="2026-12-15T12:00:00+05:30",
        end_iso="2026-12-17T10:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-dup",
        expected_version=1,
    )
    second = await hold_item(
        db,
        trip_id="trip-conc",
        item_id="item-1",
        category="HOTEL",
        title="Mountain Inn",
        price_paise=400_000,
        cancel_fee_bps=500,
        start_iso="2026-12-15T12:00:00+05:30",
        end_iso="2026-12-17T10:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-dup",
        expected_version=1,
    )
    assert first == second
    assert second["ledger"]["active_holds_paise"] == 400_000

    with pytest.raises(IdempotencyConflictError):
        await hold_item(
            db,
            trip_id="trip-conc",
            item_id="item-different",
            category="HOTEL",
            title="Other Inn",
            price_paise=100_000,
            cancel_fee_bps=0,
            start_iso="2026-12-15T12:00:00+05:30",
            end_iso="2026-12-17T10:00:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-dup",
            expected_version=2,
        )

    with pytest.raises(StaleVersionError):
        await commit_hold(
            db,
            trip_id="trip-conc",
            item_id="item-1",
            idempotency_key="commit-stale",
            expected_version=1,
        )


def test_hamilton_split_exact_conservation():
    """₹10,000.01 split across 3 equal travelers yields deterministic 333334, 333334, 333333."""
    result = hamilton_split(1_000_001, {"c": 1, "a": 1, "b": 1})
    assert result == {"a": 333_334, "b": 333_334, "c": 333_333}
    assert sum(result.values()) == 1_000_001


@pytest.mark.asyncio
async def test_bulletproof_idempotent_hold_and_commit_different_keys(db):
    """Repeated hold_item and commit_hold with different keys/stale version never double-charge."""
    await create_trip(db, "trip-replay", "Goa", 2_000_000, "init-replay")

    h1 = await hold_item(
        db,
        trip_id="trip-replay",
        item_id="flt-replay",
        category="FLIGHT",
        title="IndiGo 6E-735",
        price_paise=450_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-10T14:40:00+05:30",
        end_iso="2026-12-10T15:55:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-key-a",
        expected_version=1,
    )
    h2 = await hold_item(
        db,
        trip_id="trip-replay",
        item_id="flt-replay",
        category="FLIGHT",
        title="IndiGo 6E-735",
        price_paise=450_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-10T14:40:00+05:30",
        end_iso="2026-12-10T15:55:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-key-b",
        expected_version=1,
    )
    assert h2.get("idempotent_replay") is True
    assert h2["ledger"]["active_holds_paise"] == 450_000
    assert h2["itinerary_version"] == h1["itinerary_version"] == 2

    pay_r = await initiate_payment(db, "trip-replay", "flt-replay", idempotency_key="pay-replay-1")
    await submit_oob_payment(db, pay_r["payment_intent_id"], pin="1234", payment_method="UPI")
    c1 = await commit_hold(db, "trip-replay", "flt-replay", "commit-key-1", expected_version=2)
    c2 = await commit_hold(db, "trip-replay", "flt-replay", "commit-key-2", expected_version=2)
    assert c2.get("idempotent_replay") is True
    assert c1["item"]["pnr"] == c2["item"]["pnr"]
    assert c2["ledger"]["net_committed_paise"] == 450_000
    assert c2["ledger"]["active_holds_paise"] == 0
    assert c2["itinerary_version"] == c1["itinerary_version"] == 3

    async with db.execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE item_id = 'flt-replay' AND entry_type = 'BOOK_DEBIT'"
    ) as cur:
        assert (await cur.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_create_trip_budget_correction_before_booking(db):
    """Calling create_trip with a higher budget before any bookings updates budget and available."""
    first = await create_trip(db, "trip-corr", "Goa", 3_500_000, "init-corr-1")
    assert first["budget_paise"] == 3_500_000
    assert first["ledger"]["available_paise"] == 3_500_000

    updated = await create_trip(db, "trip-corr", "Goa", 6_000_000, "init-corr-2")
    assert updated["budget_paise"] == 6_000_000
    assert updated["ledger"]["budget_paise"] == 6_000_000
    assert updated["ledger"]["available_paise"] == 6_000_000
