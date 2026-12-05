"""Regression tests for return route direction preservation and BLR/COK isolation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from backend.catalog import get_flights
from backend.db import init_db
from backend.mcp_server import (
    AppContext,
    create_trip,
    hold_option,
    search_top_three_options,
)


@pytest_asyncio.fixture
async def mcp_ctx(tmp_path: Path):
    """Provide an isolated SQLite WAL database wrapped in an MCP Context."""
    conn = await init_db(tmp_path / "yesterday_route.sqlite3")
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=conn)))
    try:
        yield ctx
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_return_flight_preserves_bom_to_blr_direction(mcp_ctx):
    """Verify a BOM -> BLR return search and hold never resolves as an outbound BLR:BOM leg."""
    trip_id = "trip-mumbai-blr-dec13-d8q4"
    await create_trip(mcp_ctx, trip_id, "Mumbai", 15_000_000, "init-yest-bom-blr")

    search_res = await search_top_three_options(
        mcp_ctx,
        trip_id=trip_id,
        category="FLIGHT",
        destination="BLR",
        origin="BOM",
        start_iso="2026-12-16T12:00:00+05:30",
        end_iso="2026-12-16T23:59:00+05:30",
    )
    results = search_res["options"]
    assert len(results) > 0
    chosen = results[0]
    assert chosen["origin_airport_code"] == "BOM"
    assert chosen["destination_airport_code"] == "BLR"
    assert "BOM:BLR:2026-12-16:" in chosen["route_tag"]
    assert isinstance(chosen["total_price_paise"], int)

    hold = await hold_option(
        mcp_ctx,
        trip_id=trip_id,
        item_id=chosen["option_id"],
        category="FLIGHT",
        title=chosen["title"],
        price_paise=chosen["total_price_paise"],
        cancel_fee_bps=chosen["cancel_fee_bps"],
        start_iso="2026-12-16T16:00:00+05:30",
        end_iso="2026-12-16T17:50:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-yest-bom-blr-1",
        expected_version=1,
        origin="BOM",
        destination="BLR",
        option_id=chosen["option_id"],
    )
    assert hold["origin_airport_code"] == "BOM"
    assert hold["destination_airport_code"] == "BLR"
    assert hold["origin_airport_code"] != "BLR"
    assert "BOM:BLR:2026-12-16:" in hold["route_tag"]
    assert isinstance(hold["item"]["price_paise"], int)


@pytest.mark.asyncio
async def test_blr_search_excludes_non_blr_origin_flights(mcp_ctx):
    """Prevent cross-origin flights such as COK from appearing in BLR searches."""
    trip_id = "trip-blr-goi-dec12"
    await create_trip(mcp_ctx, trip_id, "Goa", 8_000_000, "init-yest-blr-goi")

    search_res = await search_top_three_options(
        mcp_ctx,
        trip_id=trip_id,
        category="FLIGHT",
        destination="GOI",
        origin="BLR",
        start_iso="2026-12-12T00:00:00+05:30",
        end_iso="2026-12-12T23:59:00+05:30",
    )
    catalog_flights = get_flights("GOI", origin="BLR", departure_date="2026-12-12")
    assert len(search_res["options"]) > 0
    assert len(catalog_flights) > 0

    for item in search_res["options"]:
        assert item["origin_airport_code"] == "BLR"
        assert item["origin_airport_code"] != "COK"
        assert isinstance(item["total_price_paise"], int)
    for item in catalog_flights:
        assert item["origin_airport_code"] == "BLR"
        assert item["origin_airport_code"] != "COK"
        assert isinstance(item["price_paise"], int)


def test_outbound_and_return_share_flight_number_with_distinct_ids():
    """Ensure outbound (BLR -> BOM) and return (BOM -> BLR) legs never share item_id values."""
    outbound = get_flights("BOM", origin="BLR", departure_date="2026-12-12")
    inbound = get_flights("BLR", origin="BOM", departure_date="2026-12-16")
    assert len(outbound) > 0
    assert len(inbound) > 0
    assert all(isinstance(f["price_paise"], int) for f in outbound)
    assert all(isinstance(f["price_paise"], int) for f in inbound)

    out_ids = {f["item_id"] for f in outbound}
    in_ids = {f["item_id"] for f in inbound}
    assert out_ids.isdisjoint(in_ids)
