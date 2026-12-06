"""Async pytest suite for linked itinerary changes and the typed MCP server."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError

from backend.db import init_db
from backend.itinerary import (
    apply_itinerary_change,
    get_itinerary_and_ledger,
    preview_itinerary_change,
)
from backend.ledger import (
    BudgetExceededError,
    StaleVersionError,
    commit_hold,
    create_trip,
    hold_item,
    initiate_payment,
    submit_oob_payment,
)
from backend.mcp_server import (
    AppContext,
    create_trip as mcp_create_trip,
    commit_hold as mcp_commit_hold,
    get_itinerary_and_ledger as mcp_get_itinerary_and_ledger,
    hold_option as mcp_hold_option,
    initiate_payment as mcp_initiate_payment,
    mcp,
    search_top_three_options as mcp_search_top_three_options,
)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    """Create a temporary file-backed SQLite database (WAL mode enabled)."""
    db_file = tmp_path / "test_itinerary.sqlite3"
    conn = await init_db(db_file)
    try:
        yield conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_mind_change_1_flight_upgrade(db):
    """Flight upgrade preview -> apply posts MODIFY_DEBIT + CANCEL_FEE and conserves paise."""
    budget = 3_500_000
    old_price = 400_000
    new_price = 550_000  # +150,000 delta
    fee_bps = 1000  # 10% of 400,000 = 40,000

    await create_trip(db, "trip-mc1", "Goa", budget, "init-mc1")
    await hold_item(
        db,
        trip_id="trip-mc1",
        item_id="flt-1",
        category="FLIGHT",
        title="IndiGo 6E-101",
        price_paise=old_price,
        cancel_fee_bps=fee_bps,
        start_iso="2026-12-10T06:00:00+05:30",
        end_iso="2026-12-10T07:15:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-flt-1",
        expected_version=1,
    )
    pay_flt1 = await initiate_payment(db, "trip-mc1", "flt-1", idempotency_key="pay-flt-1")
    await submit_oob_payment(db, pay_flt1["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-mc1", "flt-1", "commit-flt-1", expected_version=2)

    preview = await preview_itinerary_change(
        db,
        trip_id="trip-mc1",
        item_id="flt-1",
        new_start_iso="2026-12-10T09:30:00+05:30",
        new_end_iso="2026-12-10T10:45:00+05:30",
        new_price_paise=new_price,
    )
    assert preview.price_delta_paise == 150_000
    assert preview.change_fee_paise == 40_000
    assert preview.net_cash_impact_paise == 190_000
    assert preview.projected_available_paise == budget - old_price - 190_000
    assert len(preview.spoken_summary.split()) < 35

    applied = await apply_itinerary_change(
        db,
        trip_id="trip-mc1",
        item_id="flt-1",
        preview_hash=preview.preview_hash,
        idempotency_key="apply-mc1",
        expected_version=preview.expected_version,
        new_start_iso="2026-12-10T09:30:00+05:30",
        new_end_iso="2026-12-10T10:45:00+05:30",
        new_price_paise=new_price,
        new_title="Air India AI-901",
    )
    assert applied["item"]["status"] == "MODIFIED"
    assert applied["item"]["price_paise"] == new_price
    assert applied["ledger"]["total_fees_paise"] == 40_000
    assert applied["ledger"]["net_committed_paise"] == new_price + 40_000
    assert applied["ledger"]["available_paise"] == budget - (new_price + 40_000)

    async with db.execute(
        "SELECT entry_type, amount_paise FROM ledger_entries "
        "WHERE idempotency_key LIKE 'apply-mc1:%' ORDER BY entry_id ASC"
    ) as cur:
        rows = [(r["entry_type"], r["amount_paise"]) for r in await cur.fetchall()]
    assert rows == [("MODIFY_DEBIT", 150_000), ("CANCEL_FEE", 40_000)]


@pytest.mark.asyncio
async def test_mind_change_2_shorten_hotel_orphaned_dependency(db):
    """Shortening hotel by 1 night posts MODIFY_REFUND and flags activity on dropped night."""
    budget = 3_000_000
    await create_trip(db, "trip-mc2", "Jaipur", budget, "init-mc2")

    # Hotel for 3 nights: Dec 10 14:00 -> Dec 13 11:00 (600,000 paise)
    await hold_item(
        db,
        trip_id="trip-mc2",
        item_id="htl-1",
        category="HOTEL",
        title="Saffron Courtyard",
        price_paise=600_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-13T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-htl-1",
        expected_version=1,
    )
    pay_htl1 = await initiate_payment(db, "trip-mc2", "htl-1", idempotency_key="pay-htl-1")
    await submit_oob_payment(db, pay_htl1["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-mc2", "htl-1", "commit-htl-1", expected_version=2)

    # Activity on night 3 (Dec 12 19:00 -> 21:00)
    await hold_item(
        db,
        trip_id="trip-mc2",
        item_id="act-night3",
        category="ACTIVITY",
        title="Chef's Tasting Dinner",
        price_paise=110_000,
        cancel_fee_bps=0,
        start_iso="2026-12-12T19:00:00+05:30",
        end_iso="2026-12-12T21:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-act-3",
        expected_version=3,
    )
    pay_act3 = await initiate_payment(db, "trip-mc2", "act-night3", idempotency_key="pay-act-3")
    await submit_oob_payment(db, pay_act3["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-mc2", "act-night3", "commit-act-3", expected_version=4)

    # Shorten hotel to 2 nights: Dec 10 14:00 -> Dec 12 11:00 (400,000 paise)
    preview = await preview_itinerary_change(
        db,
        trip_id="trip-mc2",
        item_id="htl-1",
        new_end_iso="2026-12-12T11:00:00+05:30",
        new_price_paise=400_000,
    )
    assert preview.price_delta_paise == -200_000
    assert any("orphaned_dependency" in w and "act-night3" in w for w in preview.affected_items)

    applied = await apply_itinerary_change(
        db,
        trip_id="trip-mc2",
        item_id="htl-1",
        preview_hash=preview.preview_hash,
        idempotency_key="apply-mc2",
        expected_version=preview.expected_version,
        new_end_iso="2026-12-12T11:00:00+05:30",
        new_price_paise=400_000,
    )
    assert applied["ledger"]["net_committed_paise"] == 400_000 + 110_000
    state = await get_itinerary_and_ledger(db, "trip-mc2")
    act_item = next(i for i in state["items"] if i["item_id"] == "act-night3")
    assert act_item["status"] == "CONFIRMED"


@pytest.mark.asyncio
async def test_budget_ceiling_hidden_fee_trap(db):
    """When price_delta + change_fee > available_paise, preview raises BudgetExceededError with exact shortfall."""
    # Budget 500,000; item 400,000 (100,000 available).
    # Upgrade to 480,000 (+80,000) + 10% fee (40,000) = 120,000 impact -> shortfall 20,000!
    await create_trip(db, "trip-trap", "Kochi", 500_000, "init-trap")
    await hold_item(
        db,
        trip_id="trip-trap",
        item_id="flt-trap",
        category="FLIGHT",
        title="IndiGo 6E-200",
        price_paise=400_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-10T08:00:00+05:30",
        end_iso="2026-12-10T10:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-trap",
        expected_version=1,
    )
    pay_trap = await initiate_payment(db, "trip-trap", "flt-trap", idempotency_key="pay-trap")
    await submit_oob_payment(db, pay_trap["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-trap", "flt-trap", "commit-trap", expected_version=2)

    with pytest.raises(BudgetExceededError) as exc_info:
        await preview_itinerary_change(
            db,
            trip_id="trip-trap",
            item_id="flt-trap",
            new_price_paise=480_000,
        )
    assert exc_info.value.shortfall_paise == 20_000


@pytest.mark.asyncio
async def test_stale_preview_hash_and_version_rejected(db):
    """Applying with stale preview_hash or stale expected_version raises StaleVersionError."""
    await create_trip(db, "trip-stale", "Coorg", 2_000_000, "init-stale")
    await hold_item(
        db,
        trip_id="trip-stale",
        item_id="htl-stale",
        category="HOTEL",
        title="Palm Grove",
        price_paise=400_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-stale",
        expected_version=1,
    )
    pay_stale = await initiate_payment(db, "trip-stale", "htl-stale", idempotency_key="pay-stale")
    await submit_oob_payment(db, pay_stale["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-stale", "htl-stale", "commit-stale", expected_version=2)

    preview = await preview_itinerary_change(db, "trip-stale", "htl-stale", new_price_paise=450_000)

    with pytest.raises(StaleVersionError):
        await apply_itinerary_change(
            db,
            trip_id="trip-stale",
            item_id="htl-stale",
            preview_hash="bad-hash",
            idempotency_key="apply-bad-hash",
            expected_version=preview.expected_version,
            new_price_paise=450_000,
        )

    with pytest.raises(StaleVersionError):
        await apply_itinerary_change(
            db,
            trip_id="trip-stale",
            item_id="htl-stale",
            preview_hash=preview.preview_hash,
            idempotency_key="apply-bad-ver",
            expected_version=preview.expected_version - 1,
            new_price_paise=450_000,
        )


@pytest.mark.asyncio
async def test_mcp_server_tools_annotations_and_e2e_flow(db):
    """Verify all 9 MCP tools register with valid ToolAnnotations and execute end-to-end."""
    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}

    expected_tools = {
        "create_trip",
        "search_top_three_options",
        "record_rejection_note",
        "hold_option",
        "initiate_payment",
        "check_payment_status",
        "commit_hold",
        "preview_itinerary_change",
        "apply_itinerary_change",
        "cancel_itinerary_item",
        "get_itinerary_and_ledger",
        "add_travelers",
        "set_item_participants",
        "set_category_budgets",
        "compute_group_split",
        "prepare_confirmation_email",
        "send_confirmation_email",
        "reset_demo_data",
    }
    assert set(by_name.keys()) == expected_tools

    for ro_name in ("search_top_three_options", "preview_itinerary_change", "get_itinerary_and_ledger"):
        ann = by_name[ro_name].annotations
        assert ann is not None
        assert ann.read_only_hint is True
        assert ann.destructive_hint is None
        assert ann.idempotent_hint is None

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))

    trip_res = await mcp_create_trip(ctx, "trip-mcp", "Goa", 3_500_000, "mcp-init-1")
    assert trip_res["itinerary_version"] == 1

    search_res = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-mcp",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
    )
    chosen = search_res["options"][0]

    hold_res = await mcp_hold_option(
        ctx,
        trip_id="trip-mcp",
        item_id="mcp-flt-1",
        category="FLIGHT",
        title=chosen["title"],
        price_paise=chosen["total_price_paise"],
        cancel_fee_bps=chosen["cancel_fee_bps"],
        start_iso="2026-12-10T08:30:00+05:30",
        end_iso="2026-12-10T10:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="mcp-hold-1",
        expected_version=1,
    )
    assert hold_res["item"]["status"] == "HELD"
    expected_policy = (
        "Free cancellation"
        if chosen["cancel_fee_bps"] == 0
        else f"{chosen['cancel_fee_bps'] / 100:g}% cancellation fee"
    )
    assert hold_res["cancellation_policy_text"] == expected_policy

    # Explicit checks for 0 bps and 500 bps cancellation_policy_text
    zero_hold = await mcp_hold_option(
        ctx,
        trip_id="trip-mcp",
        item_id="mcp-htl-0",
        category="HOTEL",
        title="Free Cancel Stay",
        price_paise=100_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-11T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="mcp-hold-0bps",
        expected_version=2,
    )
    assert zero_hold["cancellation_policy_text"] == "Free cancellation"

    five_hold = await mcp_hold_option(
        ctx,
        trip_id="trip-mcp",
        item_id="mcp-htl-5",
        category="HOTEL",
        title="5% Cancel Stay",
        price_paise=100_000,
        cancel_fee_bps=500,
        start_iso="2026-12-11T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="mcp-hold-500bps",
        expected_version=3,
    )
    assert five_hold["cancellation_policy_text"] == "5% cancellation fee"

    pay_mcp1 = await mcp_initiate_payment(ctx, "trip-mcp", "mcp-flt-1", idempotency_key="mcp-pay-1")
    await submit_oob_payment(db, pay_mcp1["payment_intent_id"], pin="1234", payment_method="UPI")
    commit_res = await mcp_commit_hold(ctx, "trip-mcp", "mcp-flt-1", "mcp-commit-1", expected_version=4)
    assert commit_res["item"]["status"] == "CONFIRMED"

    state = await mcp_get_itinerary_and_ledger(ctx, "trip-mcp")
    assert state["itinerary_version"] == 5
    assert len(state["items"]) == 3

    # Domain error maps to ToolError
    with pytest.raises(ToolError, match="Stale itinerary version"):
        await mcp_hold_option(
            ctx,
            trip_id="trip-mcp",
            item_id="mcp-flt-2",
            category="FLIGHT",
            title="Duplicate",
            price_paise=100_000,
            cancel_fee_bps=0,
            start_iso="2026-12-10T12:00:00+05:30",
            end_iso="2026-12-10T13:00:00+05:30",
            ttl_seconds=300,
            idempotency_key="mcp-hold-2",
            expected_version=1,
        )


@pytest.mark.asyncio
async def test_transit_arrival_shift_flags_transfer_pickup_adjustment(db):
    """Shifting a TRAIN arrival time flags an active TRANSFER item for pickup adjustment."""
    await create_trip(db, "trip-trf", "Goa", 3_000_000, "init-trf")
    await hold_item(
        db,
        trip_id="trip-trf",
        item_id="trn-1",
        category="TRAIN",
        title="Vande Bharat Express",
        price_paise=180_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-10T06:00:00+05:30",
        end_iso="2026-12-10T14:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-trn-1",
        expected_version=1,
    )
    pay_trn1 = await initiate_payment(db, "trip-trf", "trn-1", idempotency_key="pay-trn-1")
    await submit_oob_payment(db, pay_trn1["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-trf", "trn-1", "commit-trn-1", expected_version=2)

    await hold_item(
        db,
        trip_id="trip-trf",
        item_id="trf-1",
        category="TRANSFER",
        title="Goa AC Sedan Cab",
        price_paise=95_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T14:15:00+05:30",
        end_iso="2026-12-10T15:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-trf-shift",
        expected_version=3,
    )
    pay_trf_s = await initiate_payment(db, "trip-trf", "trf-1", idempotency_key="pay-trf-shift")
    await submit_oob_payment(db, pay_trf_s["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-trf", "trf-1", "commit-trf-shift", expected_version=4)

    preview = await preview_itinerary_change(
        db,
        trip_id="trip-trf",
        item_id="trn-1",
        new_start_iso="2026-12-10T07:30:00+05:30",
        new_end_iso="2026-12-10T16:00:00+05:30",
    )
    assert any("transfer_pickup_adjustment" in w and "trf-1" in w for w in preview.affected_items)


def test_http_app_health_and_mcp_routes():
    """GET /health returns 200 OK without touching SQLite while /mcp remains mounted."""
    from starlette.testclient import TestClient
    from backend.mcp_server import create_http_app

    app = create_http_app()
    route_paths = {getattr(r, "path", None) for r in app.router.routes}
    assert "/health" in route_paths
    assert "/mcp" in route_paths

    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "hear-it-pick-it-book-it"}


@pytest.mark.asyncio
async def test_hotel_checkin_checkout_normalization_and_late_flight_alignment(db):
    """HOTEL 00:00/23:59 times normalize to 14:00/11:00 and align after late transit arrival."""
    await create_trip(db, "trip-norm", "Goa", 3_000_000, "init-norm")

    # Case 1: No late transit -> 00:00:00 / 23:59:00 normalize to 14:00:00 / 11:00:00
    h1 = await hold_item(
        db,
        trip_id="trip-norm",
        item_id="htl-norm-1",
        category="HOTEL",
        title="Verandah Goa",
        price_paise=400_000,
        cancel_fee_bps=0,
        start_iso="2026-12-15T00:00:00+05:30",
        end_iso="2026-12-17T23:59:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-norm-1",
        expected_version=1,
    )
    assert h1["item"]["start_iso"] == "2026-12-15T14:00:00+05:30"
    assert h1["item"]["end_iso"] == "2026-12-17T11:00:00+05:30"

    # Case 2: Late flight landing at 16:30 on Dec 10 aligns hotel check-in to 16:30
    await hold_item(
        db,
        trip_id="trip-norm",
        item_id="flt-late",
        category="FLIGHT",
        title="IndiGo 6E-735",
        price_paise=500_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T15:15:00+05:30",
        end_iso="2026-12-10T16:30:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-flt-late",
        expected_version=2,
    )
    pay_late = await initiate_payment(db, "trip-norm", "flt-late", idempotency_key="pay-flt-late")
    await submit_oob_payment(db, pay_late["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-norm", "flt-late", "commit-flt-late", expected_version=3)

    h2 = await hold_item(
        db,
        trip_id="trip-norm",
        item_id="htl-norm-2",
        category="HOTEL",
        title="Palm Grove Goa",
        price_paise=400_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-12T00:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-norm-2",
        expected_version=4,
    )
    assert h2["item"]["start_iso"] == "2026-12-10T16:30:00+05:30"
    assert h2["item"]["end_iso"] == "2026-12-12T11:00:00+05:30"


@pytest.mark.asyncio
async def test_commit_hold_returns_cancellation_policy_text(db):
    """commit_hold MCP tool includes exact cancellation_policy_text for 0 and 500 bps."""
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await create_trip(db, "trip-pol", "Goa", 3_000_000, "init-pol")

    await mcp_hold_option(
        ctx,
        trip_id="trip-pol",
        item_id="pol-0",
        category="HOTEL",
        title="Free Hotel",
        price_paise=200_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-11T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-pol-0",
        expected_version=1,
    )
    pay_pol0 = await mcp_initiate_payment(ctx, "trip-pol", "pol-0", idempotency_key="pay-pol-0")
    await submit_oob_payment(db, pay_pol0["payment_intent_id"], pin="1234", payment_method="UPI")
    c0 = await mcp_commit_hold(ctx, "trip-pol", "pol-0", "commit-pol-0", expected_version=2)
    assert c0["cancellation_policy_text"] == "Free cancellation"

    await mcp_hold_option(
        ctx,
        trip_id="trip-pol",
        item_id="pol-500",
        category="FLIGHT",
        title="5% Flight",
        price_paise=400_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T09:00:00+05:30",
        end_iso="2026-12-10T10:15:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-pol-500",
        expected_version=3,
    )
    pay_pol500 = await mcp_initiate_payment(ctx, "trip-pol", "pol-500", idempotency_key="pay-pol-500")
    await submit_oob_payment(db, pay_pol500["payment_intent_id"], pin="1234", payment_method="UPI")
    c5 = await mcp_commit_hold(ctx, "trip-pol", "pol-500", "commit-pol-500", expected_version=4)
    assert c5["cancellation_policy_text"] == "5% cancellation fee"


def test_mcp_server_instructions_present():
    """MCPServer exposes non-empty server instructions referencing core booking tools."""
    from backend.mcp_server import mcp

    assert isinstance(mcp.instructions, str) and mcp.instructions.strip()
    assert "create_trip" in mcp.instructions
    assert "commit_hold" in mcp.instructions


@pytest.mark.asyncio
async def test_concurrent_begin_immediate_serialized(db):
    """Concurrent begin_immediate transactions on a shared connection serialize without collision."""
    import asyncio
    from backend.db import begin_immediate

    async def _write_trip(tid: str, delay: float) -> None:
        async with begin_immediate(db):
            await asyncio.sleep(delay)
            await db.execute(
                "INSERT INTO trips (trip_id, destination, budget_paise, itinerary_version, created_at) "
                "VALUES (?, 'Goa', 1000000, 1, '2026-12-01T00:00:00+00:00')",
                (tid,),
            )

    await asyncio.gather(_write_trip("trip-conc-1", 0.05), _write_trip("trip-conc-2", 0.05))

    async with db.execute(
        "SELECT trip_id FROM trips WHERE trip_id IN ('trip-conc-1', 'trip-conc-2') ORDER BY trip_id"
    ) as cur:
        rows = [r["trip_id"] for r in await cur.fetchall()]
    assert rows == ["trip-conc-1", "trip-conc-2"]
