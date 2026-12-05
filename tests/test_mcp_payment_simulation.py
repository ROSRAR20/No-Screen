"""Automated tests for integer-paise simulated payment gateway and commit_hold payment gate."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from backend.db import init_db
from backend.mcp_server import (
    AppContext,
    add_travelers,
    commit_hold,
    create_trip,
    get_itinerary_and_ledger,
    hold_option,
    simulate_payment,
)


@pytest_asyncio.fixture
async def mcp_ctx(tmp_path: Path):
    """Provide an isolated SQLite WAL database wrapped in an MCP Context."""
    conn = await init_db(tmp_path / "payment_gateway.sqlite3")
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=conn)))
    try:
        yield ctx, conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_successful_payment_enables_commit_hold(mcp_ctx):
    """Verify hold_option -> simulate_payment(SUCCESS) -> commit_hold succeeds and generates a PNR."""
    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-pay-ok", "Goa", 5_000_000, "init-pay-ok")

    hold = await hold_option(
        ctx,
        trip_id="trip-pay-ok",
        item_id="hold-pay-1",
        category="HOTEL",
        title="Goa Bay Resort",
        price_paise=1_200_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-pay-1-key",
        expected_version=1,
    )
    assert hold["item"]["status"] == "HELD"

    payment = await simulate_payment(
        ctx,
        trip_id="trip-pay-ok",
        hold_id=hold["hold_id"],
        payment_method="UPI",
        scenario="SUCCESS",
        idempotency_key="pay-ok-key-1",
    )
    assert payment["success"] is True
    assert payment["status"] == "SUCCEEDED"
    assert payment["payment_id"].startswith("PAY-")
    assert type(payment["amount_paise"]) is int
    assert payment["amount_paise"] == 1_200_000

    committed = await commit_hold(
        ctx,
        trip_id="trip-pay-ok",
        item_id=hold["hold_id"],
        idempotency_key="commit-pay-ok-1",
        expected_version=2,
    )
    assert committed["item"]["status"] == "CONFIRMED"
    assert committed["item"]["pnr"].startswith("HIPB-HOT-")
    assert committed["ledger"]["net_committed_paise"] == 1_200_000
    assert committed["ledger"]["active_holds_paise"] == 0

    async with db.execute(
        "SELECT status, amount_paise, payment_method FROM payments WHERE trip_id = ? AND hold_id = ?",
        ("trip-pay-ok", "hold-pay-1"),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    assert row["status"] == "SUCCEEDED"
    assert row["amount_paise"] == 1_200_000
    assert row["payment_method"] == "UPI"


@pytest.mark.asyncio
async def test_commit_hold_fails_without_prior_payment(mcp_ctx):
    """Verify calling commit_hold directly after hold_option without payment returns PAYMENT_REQUIRED."""
    ctx, _ = mcp_ctx
    await create_trip(ctx, "trip-no-pay", "Goa", 4_000_000, "init-no-pay")

    hold = await hold_option(
        ctx,
        trip_id="trip-no-pay",
        item_id="hold-no-pay",
        category="HOTEL",
        title="Unpaid Villa",
        price_paise=900_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-no-pay-key",
        expected_version=1,
    )

    res = await commit_hold(
        ctx,
        trip_id="trip-no-pay",
        item_id=hold["hold_id"],
        idempotency_key="commit-no-pay",
        expected_version=2,
    )
    assert res == {
        "success": False,
        "error": "PAYMENT_REQUIRED",
        "message": "Cannot commit booking without an authorized payment. Call simulate_payment first.",
    }

    state = await get_itinerary_and_ledger(ctx, "trip-no-pay")
    assert state["items"][0]["status"] == "HELD"
    assert state["items"][0]["pnr"] is None
    assert state["itinerary_version"] == 2
    assert state["ledger"]["active_holds_paise"] == 900_000
    assert state["ledger"]["net_committed_paise"] == 0


@pytest.mark.asyncio
async def test_declined_payment_leaves_hold_uncommitted(mcp_ctx):
    """Verify DECLINED_INSUFFICIENT_FUNDS (and TIMEOUT / TRIP_NOT_FOUND) leave the hold intact."""
    ctx, _ = mcp_ctx

    missing_trip = await simulate_payment(
        ctx,
        trip_id="trip-does-not-exist",
        hold_id="hold-x",
        payment_method="UPI",
        scenario="SUCCESS",
    )
    assert missing_trip["success"] is False
    assert missing_trip["error"] == "TRIP_NOT_FOUND"

    await create_trip(ctx, "trip-declined", "Jaipur", 3_000_000, "init-declined")
    hold = await hold_option(
        ctx,
        trip_id="trip-declined",
        item_id="hold-declined-1",
        category="HOTEL",
        title="Jaipur Palace Stay",
        price_paise=800_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-14T14:00:00+05:30",
        end_iso="2026-12-16T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-declined-key",
        expected_version=1,
    )

    declined = await simulate_payment(
        ctx,
        trip_id="trip-declined",
        hold_id=hold["hold_id"],
        payment_method="CARD",
        scenario="DECLINED_INSUFFICIENT_FUNDS",
        idempotency_key="pay-declined-1",
    )
    assert declined["success"] is False
    assert declined["status"] == "DECLINED"
    assert declined["error"] == "DECLINED_INSUFFICIENT_FUNDS"
    assert declined["amount_paise"] == 800_000

    timed_out = await simulate_payment(
        ctx,
        trip_id="trip-declined",
        hold_id=hold["hold_id"],
        payment_method="NETBANKING",
        scenario="TIMEOUT",
        idempotency_key="pay-timeout-1",
    )
    assert timed_out["success"] is False
    assert timed_out["status"] == "FAILED"
    assert timed_out["error"] == "PAYMENT_TIMEOUT"

    # commit_hold still returns PAYMENT_REQUIRED because neither attempt succeeded
    blocked = await commit_hold(
        ctx,
        trip_id="trip-declined",
        item_id=hold["hold_id"],
        idempotency_key="commit-after-decline",
        expected_version=2,
    )
    assert blocked["success"] is False
    assert blocked["error"] == "PAYMENT_REQUIRED"

    state = await get_itinerary_and_ledger(ctx, "trip-declined")
    assert state["items"][0]["status"] == "HELD"
    assert state["ledger"]["active_holds_paise"] == 800_000
    assert state["ledger"]["net_committed_paise"] == 0


@pytest.mark.asyncio
async def test_payment_idempotency_key(mcp_ctx):
    """Verify calling simulate_payment twice with identical idempotency_key returns cached record with no duplicate rows."""
    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-idem-pay", "Kochi", 4_000_000, "init-idem-pay")
    await hold_option(
        ctx,
        trip_id="trip-idem-pay",
        item_id="hold-idem-1",
        category="HOTEL",
        title="Fort Kochi Inn",
        price_paise=600_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-idem-key",
        expected_version=1,
    )

    first = await simulate_payment(
        ctx,
        trip_id="trip-idem-pay",
        hold_id="hold-idem-1",
        payment_method="UPI",
        scenario="SUCCESS",
        idempotency_key="pay-idem-unique-1",
    )
    second = await simulate_payment(
        ctx,
        trip_id="trip-idem-pay",
        hold_id="hold-idem-1",
        payment_method="CARD",
        scenario="DECLINED_INSUFFICIENT_FUNDS",
        idempotency_key="pay-idem-unique-1",
    )
    assert first["success"] is True
    assert second["idempotent_replay"] is True
    assert second["payment_id"] == first["payment_id"]
    assert second["status"] == "SUCCEEDED"
    assert second["amount_paise"] == first["amount_paise"] == 600_000

    async with db.execute(
        "SELECT COUNT(*) FROM payments WHERE idempotency_key = ?",
        ("pay-idem-unique-1",),
    ) as cur:
        assert (await cur.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_cross_trip_payment_rejected(mcp_ctx):
    """Verify Trip B cannot authorize payment for a hold belonging to Trip A."""
    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-pay-a", "Goa", 5_000_000, "init-pay-a")
    await create_trip(ctx, "trip-pay-b", "Jaipur", 5_000_000, "init-pay-b")

    hold_a = await hold_option(
        ctx,
        trip_id="trip-pay-a",
        item_id="hold-a-only",
        category="HOTEL",
        title="Trip A Resort",
        price_paise=1_000_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-a-key",
        expected_version=1,
    )

    cross = await simulate_payment(
        ctx,
        trip_id="trip-pay-b",
        hold_id=hold_a["hold_id"],
        payment_method="UPI",
        scenario="SUCCESS",
        idempotency_key="pay-cross-b",
    )
    assert cross["success"] is False
    assert cross["error"] == "HOLD_NOT_FOUND"
    assert "trip-pay-a" not in cross["message"]
    assert "Trip A Resort" not in cross["message"]

    async with db.execute(
        "SELECT COUNT(*) FROM payments WHERE trip_id = 'trip-pay-b'"
    ) as cur:
        assert (await cur.fetchone())[0] == 0

    # Personal cap violation check: traveler cap 500,000 < held item 800,000
    await create_trip(ctx, "trip-cap-pay", "Goa", 4_000_000, "init-cap-pay")
    await add_travelers(
        ctx,
        "trip-cap-pay",
        [
            {
                "traveler_id": "t-cap-1",
                "name": "Capped Traveler",
                "email": "capped@gmail.com",
                "max_personal_budget_paise": 500_000,
            }
        ],
    )
    await hold_option(
        ctx,
        trip_id="trip-cap-pay",
        item_id="hold-over-cap",
        category="HOTEL",
        title="Over Cap Resort",
        price_paise=800_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-over-cap-key",
        expected_version=1,
    )
    cap_res = await simulate_payment(
        ctx,
        trip_id="trip-cap-pay",
        hold_id="hold-over-cap",
        payment_method="UPI",
        scenario="SUCCESS",
    )
    assert cap_res["success"] is False
    assert cap_res["error"] == "PERSONAL_CAP_EXCEEDED"
