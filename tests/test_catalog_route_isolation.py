"""Regression tests for composite flight route key isolation in backend.catalog."""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from backend.catalog import (
    CATALOG,
    find_catalog_flight,
    get_flights,
    normalize_airport_code,
)
from backend.db import init_db
from backend.decision import search_top_three_options
from backend.ledger import create_trip


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    """Create a temporary file-backed SQLite database (WAL mode enabled)."""
    db_file = tmp_path / "test_route_isolation.sqlite3"
    conn = await init_db(db_file)
    try:
        yield conn
    finally:
        await conn.close()


def test_airport_code_normalization():
    """City and airport aliases normalize cleanly to uppercase IATA/metro codes."""
    assert normalize_airport_code("Bengaluru") == "BLR"
    assert normalize_airport_code("Bengaluru (BLR)") == "BLR"
    assert normalize_airport_code("Cochin") == "COK"
    assert normalize_airport_code("Bombay") == "BOM"
    assert normalize_airport_code("Dabolim") == "GOI"
    assert normalize_airport_code("Mopa") == "GOX"
    assert normalize_airport_code("gox") == "GOX"


def test_blr_origin_queries_never_return_cok_or_cross_origin_flights():
    """Fetching or looking up flights from BLR never returns COK or non-BLR origin flights."""
    for dest in ("Goa", "GOI", "GOX", "COK", "BOM", "DEL", "HYD", "JAI", "Udaipur"):
        flights = get_flights(dest, origin="BLR")
        assert len(flights) >= 1
        for flt in flights:
            assert flt["origin_airport_code"] == "BLR"
            assert flt["origin_airport"] == "BLR (Kempegowda)"
            assert flt["destination_airport_code"]
            assert flt["destination_airport"]
            assert flt["origin_airport_code"] != "COK"

    # Specific Goa airport isolation: GOI vs GOX
    goi_flights = get_flights("GOI", origin="BLR")
    gox_flights = get_flights("GOX", origin="BLR")
    assert len(goi_flights) >= 1
    assert len(gox_flights) >= 1
    assert all(f["destination_airport_code"] == "GOI" for f in goi_flights)
    assert all(f["destination_airport_code"] == "GOX" for f in gox_flights)

    # Colliding AI-840 lookup restricted to origin='BLR' must never return COK->BLR AI-840
    cok_to_blr_ai840 = next(
        f for f in get_flights("BLR", origin="COK") if f["flight_number"] == "AI-840"
    )
    assert cok_to_blr_ai840["origin_airport_code"] == "COK"
    assert cok_to_blr_ai840["destination_airport_code"] == "BLR"

    # Passing COK's option_id under an origin='BLR' query must NOT return COK's flight
    assert (
        find_catalog_flight(
            option_id=cok_to_blr_ai840["option_id"],
            destination="BLR",
            origin="BLR",
        )
        is None
    )

    blr_to_goa_ai840 = find_catalog_flight(
        title="Air India AI-840 (17:20)",
        destination="Goa",
        origin="BLR",
    )
    assert blr_to_goa_ai840 is not None
    assert blr_to_goa_ai840["origin_airport_code"] == "BLR"
    assert blr_to_goa_ai840["destination_airport_code"] == "GOX"

    blr_to_goi_6e735 = find_catalog_flight(
        title="IndiGo 6E-735 (14:40)",
        destination="GOI",
        origin="BLR",
    )
    assert blr_to_goi_6e735 is not None
    assert blr_to_goi_6e735["origin_airport_code"] == "BLR"
    assert blr_to_goi_6e735["destination_airport_code"] == "GOI"


def test_colliding_flight_numbers_have_distinct_item_ids_and_integer_paise():
    """Colliding flight numbers across corridors and dates produce distinct item_ids and int prices."""
    blr_gox = find_catalog_flight(
        title="Air India AI-840 (17:20)",
        destination="GOX",
        origin="BLR",
        departure_date="2026-12-13",
    )
    del_gox = find_catalog_flight(
        title="Air India AI-840 (17:20)",
        destination="GOX",
        origin="DEL",
        departure_date="2026-12-13",
    )
    cok_blr = find_catalog_flight(
        title="Air India AI-840 (17:20)",
        destination="BLR",
        origin="COK",
        departure_date="2026-12-13",
    )
    bom_cok = find_catalog_flight(
        title="Air India AI-840 (17:20)",
        destination="COK",
        origin="BOM",
        departure_date="2026-12-13",
    )
    blr_gox_next_day = find_catalog_flight(
        title="Air India AI-840 (17:20)",
        destination="GOX",
        origin="BLR",
        departure_date="2026-12-15",
    )
    blr_goi = find_catalog_flight(
        title="IndiGo 6E-735 (14:40)",
        destination="GOI",
        origin="BLR",
        departure_date="2026-12-13",
    )
    cok_goi_fallback = find_catalog_flight(
        title="IndiGo 6E-735 (14:40)",
        destination="GOI",
        origin="COK",
        departure_date="2026-12-13",
    )

    found = [blr_gox, del_gox, cok_blr, bom_cok, blr_gox_next_day, blr_goi, cok_goi_fallback]
    assert all(item is not None for item in found)

    item_ids = [item["item_id"] for item in found if item is not None]
    assert len(set(item_ids)) == 7
    assert blr_gox["origin_airport_code"] == "BLR"
    assert del_gox["origin_airport_code"] == "DEL"
    assert cok_blr["origin_airport_code"] == "COK"
    assert bom_cok["origin_airport_code"] == "BOM"
    assert blr_goi["origin_airport_code"] == "BLR"
    assert blr_goi["destination_airport_code"] == "GOI"
    assert cok_goi_fallback["origin_airport_code"] == "COK"
    assert cok_goi_fallback["destination_airport_code"] == "GOI"

    # Unseeded fallback routes with colliding flight numbers stay isolated too
    blr_udr = get_flights("UDR", origin="BLR", departure_date="2026-12-13")
    cok_udr = get_flights("UDR", origin="COK", departure_date="2026-12-13")
    assert {f["item_id"] for f in blr_udr}.isdisjoint({f["item_id"] for f in cok_udr})
    assert all(f["origin_airport_code"] == "BLR" and f["destination_airport_code"] == "UDR" for f in blr_udr)
    assert all(f["origin_airport_code"] == "COK" and f["destination_airport_code"] == "UDR" for f in cok_udr)

    # Every flight price across seeded and fallback items is strict integer paise ending in 00
    for item in CATALOG["FLIGHT"] + blr_udr + cok_udr:
        assert type(item["price_paise"]) is int
        assert item["price_paise"] % 100 == 0
        assert item["origin_airport_code"]
        assert item["origin_airport"]
        assert item["destination_airport_code"]
        assert item["destination_airport"]


@pytest.mark.asyncio
async def test_search_top_three_options_preserves_blr_origin_isolation(db):
    """search_top_three_options for BLR->GOA returns only BLR-origin flights, never COK."""
    await create_trip(db, "trip-iso", "Goa", 5_000_000, "init-iso")
    res = await search_top_three_options(
        db,
        trip_id="trip-iso",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T00:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
    )
    assert len(res.options) == 3
    for opt in res.options:
        assert opt.option_id.startswith("FLT-BLR-")
        assert type(opt.total_price_paise) is int
        matched = find_catalog_flight(option_id=opt.option_id, destination="Goa", origin="BLR")
        assert matched is not None
        assert matched["origin_airport_code"] == "BLR"


@pytest.mark.asyncio
async def test_mcp_search_and_hold_convenience_flight_records_blr_never_cok(db):
    """Searching from BLR and holding convenience/AI-840 flights persists BLR (never COK)."""
    import json
    from types import SimpleNamespace
    from backend.mcp_server import (
        AppContext,
        create_trip as mcp_create_trip,
        get_itinerary_and_ledger as mcp_get_itinerary_and_ledger,
        hold_option as mcp_hold_option,
        search_top_three_options as mcp_search_top_three_options,
    )

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-blr-hold", "Goa", 8_000_000, "init-blr-hold")

    # 1. Search evening flights BLR -> Goa (includes convenience + AI-840)
    search_res = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-blr-hold",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T17:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
    )
    assert len(search_res["options"]) == 3
    for opt in search_res["options"]:
        assert opt["origin_airport_code"] == "BLR"
        assert opt["origin_airport"] == "BLR (Kempegowda)"
        assert opt["origin_airport_code"] != "COK"

    conv_opt = next(o for o in search_res["options"] if o["archetype"] == "convenience")
    hold_conv = await mcp_hold_option(
        ctx,
        trip_id="trip-blr-hold",
        item_id=conv_opt["option_id"],
        category="FLIGHT",
        title=conv_opt["title"],
        price_paise=conv_opt["total_price_paise"],
        cancel_fee_bps=conv_opt["cancel_fee_bps"],
        start_iso="2026-12-13T17:20:00+05:30",
        end_iso="2026-12-13T18:35:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-blr-conv",
        expected_version=1,
    )
    assert hold_conv["origin_airport_code"] == "BLR"
    assert hold_conv["origin_airport"] == "BLR (Kempegowda)"
    assert hold_conv["item"]["metadata"]["origin_airport_code"] == "BLR"
    assert hold_conv["item"]["metadata"]["origin_airport"] == "BLR (Kempegowda)"

    # 2. Explicitly hold AI-840 from BLR with custom item_id + origin='BLR' (COK->BLR AI-840 also exists)
    ai840 = next(f for f in get_flights("Goa", origin="BLR") if f["flight_number"] == "AI-840")
    hold_ai840 = await mcp_hold_option(
        ctx,
        trip_id="trip-blr-hold",
        item_id="custom-flt-ai840",
        category="FLIGHT",
        title=ai840["title"],
        price_paise=ai840["price_paise"],
        cancel_fee_bps=ai840["cancel_fee_bps"],
        start_iso="2026-12-13T17:20:00+05:30",
        end_iso="2026-12-13T18:35:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-blr-ai840",
        expected_version=2,
        origin="BLR",
        destination="Goa",
        option_id=ai840["option_id"],
    )
    assert hold_ai840["origin_airport_code"] == "BLR"
    assert hold_ai840["origin_airport"] == "BLR (Kempegowda)"
    assert hold_ai840["destination_airport_code"] == ai840["destination_airport_code"]
    assert hold_ai840["item"]["metadata"]["origin_airport_code"] == "BLR"

    # Verify persisted SQLite metadata_json via get_itinerary_and_ledger
    state = await mcp_get_itinerary_and_ledger(ctx, "trip-blr-hold")
    for item in state["items"]:
        meta = json.loads(item["metadata_json"])
        assert meta["origin_airport_code"] == "BLR"
        assert meta["origin_airport"] == "BLR (Kempegowda)"
