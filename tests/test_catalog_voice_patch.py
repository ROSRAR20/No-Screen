"""Tests for enriched flight airport metadata and spoken date/time/airport labels."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from backend.catalog import get_flights
from backend.db import init_db
from backend.mcp_server import (
    AppContext,
    create_trip as mcp_create_trip,
    hold_option as mcp_hold_option,
    mcp,
    search_top_three_options as mcp_search_top_three_options,
)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    """Create a temporary file-backed SQLite database (WAL mode enabled)."""
    db_file = tmp_path / "test_catalog_voice_patch.sqlite3"
    conn = await init_db(db_file)
    try:
        yield conn
    finally:
        await conn.close()


def test_catalog_flights_include_airport_labels_and_metadata():
    """All catalog flights (seeded and fallback) include airport codes, labels, and display metadata."""
    blr_goa = get_flights("Goa", origin="BLR")
    assert len(blr_goa) >= 10

    for item in blr_goa:
        assert item["origin_airport"] == "BLR (Kempegowda)"
        assert item["destination_airport"] in (
            "GOI (Dabolim - South Goa)",
            "GOX (Mopa - North Goa)",
        )
        assert item["display_name"].startswith(f"{item['airline']} {item['flight_number']} to ")
        assert item["departure_date_str"]
        assert item["metadata"]["origin_airport"] == item["origin_airport"]
        assert item["metadata"]["destination_airport"] == item["destination_airport"]
        assert item["metadata"]["display_name"] == item["display_name"]
        assert item["metadata"]["departure_date_str"] == item["departure_date_str"]

    by_fnum = {item["flight_number"]: item for item in blr_goa}
    assert by_fnum["6E-735"]["airport_code"] == "GOI"
    assert by_fnum["6E-735"]["arrival_airport"] == "Dabolim (GOI, South Goa)"
    assert by_fnum["6E-735"]["display_name"] == "IndiGo 6E-735 to Dabolim (GOI, South Goa)"
    assert any(item["airport_code"] == "GOX" for item in blr_goa)

    bom_fallback = get_flights("Udaipur", origin="BOM")
    assert all(
        f["origin_airport"] == "BOM (Chhatrapati Shivaji)" and f["display_name"]
        for f in bom_fallback
    )


@pytest.mark.asyncio
async def test_mcp_search_and_hold_expose_flight_date_time_and_airport(db):
    """search_top_three_options and hold_option expose date, time, arrival_airport, airport_code, and guidance."""
    tools = {t.name: t for t in await mcp.list_tools()}
    expected_phrase = (
        "Always speak the departure date and the exact arrival airport "
        "(e.g. Dabolim GOI vs Mopa GOX) when presenting flight choices."
    )
    assert expected_phrase in (tools["search_top_three_options"].description or "")
    assert expected_phrase in (tools["hold_option"].description or "")

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-flt-meta", "Goa", 5_000_000, "init-flt-meta")

    search_res = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-flt-meta",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T00:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
    )
    assert len(search_res["options"]) == 3
    for opt in search_res["options"]:
        assert opt["departure_date"] == "Dec 13, 2026"
        assert opt["departure_time"]
        assert opt["airport_code"] in ("GOI", "GOX")
        assert opt["arrival_airport"] in ("Dabolim (GOI, South Goa)", "Mopa (GOX, North Goa)")

    # Hold IndiGo 6E-735 explicitly and verify exact fields returned by hold_option
    flt_6e735 = next(f for f in get_flights("Goa", origin="BLR") if f["flight_number"] == "6E-735")
    hold_res = await mcp_hold_option(
        ctx,
        trip_id="trip-flt-meta",
        item_id="hold-6e735",
        category="FLIGHT",
        title=flt_6e735["title"],
        price_paise=flt_6e735["price_paise"],
        cancel_fee_bps=flt_6e735["cancel_fee_bps"],
        start_iso="2026-12-13T14:40:00+05:30",
        end_iso="2026-12-13T15:50:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-flt-meta-1",
        expected_version=1,
    )
    assert hold_res["departure_date"] == "Dec 13, 2026"
    assert hold_res["departure_time"] == "2:40 PM"
    assert hold_res["arrival_airport"] == "Dabolim (GOI, South Goa)"
    assert hold_res["airport_code"] == "GOI"
