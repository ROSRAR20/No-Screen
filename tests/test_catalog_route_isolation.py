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
        assert opt.option_id.startswith("FLI:BLR:")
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


def test_return_flight_directional_ids_and_bom_blr_isolation():
    """BOM -> BLR on Dec 16 returns strictly BOM-origin flights with FLI:BOM:BLR:date:flight tags."""
    from backend.catalog import get_item

    outbound = get_flights("BOM", origin="BLR", departure_date="2026-12-16")
    inbound = get_flights("BLR", origin="BOM", departure_date="2026-12-16")

    assert len(outbound) >= 10
    assert len(inbound) >= 10
    assert all(
        f["origin_airport_code"] == "BLR" and f["destination_airport_code"] == "BOM"
        for f in outbound
    )
    assert all(
        f["origin_airport_code"] == "BOM" and f["destination_airport_code"] == "BLR"
        for f in inbound
    )

    out_ids = {f["item_id"] for f in outbound}
    in_ids = {f["item_id"] for f in inbound}
    assert out_ids.isdisjoint(in_ids)

    ix415_in = next(f for f in inbound if f["flight_number"] == "IX-415")
    ix415_out = next(f for f in outbound if f["flight_number"] == "IX-415")
    assert ix415_in["item_id"] == "FLI:BOM:BLR:2026-12-16:IX-415"
    assert ix415_in["route_tag"] == "BOM:BLR:2026-12-16:IX-415"
    assert ix415_out["item_id"] == "FLI:BLR:BOM:2026-12-16:IX-415"
    assert ix415_out["route_tag"] == "BLR:BOM:2026-12-16:IX-415"
    assert ix415_in["item_id"] != ix415_out["item_id"]

    # Direct get_item resolution parses FLI:BOM:BLR:2026-12-16:IX-415 strictly
    resolved_in = get_item("FLI:BOM:BLR:2026-12-16:IX-415")
    assert resolved_in is not None
    assert resolved_in["origin_airport_code"] == "BOM"
    assert resolved_in["destination_airport_code"] == "BLR"
    assert resolved_in["route_tag"].startswith("BOM:BLR:")
    assert resolved_in["route_tag"] == "BOM:BLR:2026-12-16:IX-415"

    # Strict directional lookup must reject reverse-direction item IDs
    assert (
        find_catalog_flight(
            option_id="FLI:BLR:BOM:2026-12-16:IX-415",
            destination="BLR",
            origin="BOM",
        )
        is None
    )


@pytest.mark.asyncio
async def test_mcp_hold_option_return_flight_bom_to_blr_preserves_direction(db):
    """Holding BOM -> BLR IX-415 on Dec 16 records origin=BOM, destination=BLR, and route_tag=BOM:BLR:..."""
    import json
    from types import SimpleNamespace
    from backend.ledger import submit_oob_payment
    from backend.mcp_server import (
        AppContext,
        commit_hold as mcp_commit_hold,
        create_trip as mcp_create_trip,
        get_itinerary_and_ledger as mcp_get_itinerary_and_ledger,
        hold_option as mcp_hold_option,
        initiate_payment as mcp_initiate_payment,
        search_top_three_options as mcp_search_top_three_options,
    )

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-bom-ret", "Mumbai", 15_000_000, "init-bom-ret")

    # Book outbound BLR -> BOM first (Dec 12)
    out_search = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-bom-ret",
        category="FLIGHT",
        destination="BOM",
        origin="BLR",
        start_iso="2026-12-12T17:00:00+05:30",
        end_iso="2026-12-12T23:59:00+05:30",
    )
    out_opt = out_search["options"][0]
    assert out_opt["origin_airport_code"] == "BLR"
    assert out_opt["destination_airport_code"] == "BOM"
    assert out_opt["route_tag"].startswith("BLR:BOM:2026-12-12:")
    out_hold = await mcp_hold_option(
        ctx,
        trip_id="trip-bom-ret",
        item_id=out_opt["option_id"],
        category="FLIGHT",
        title=out_opt["title"],
        price_paise=out_opt["total_price_paise"],
        cancel_fee_bps=out_opt["cancel_fee_bps"],
        start_iso="2026-12-12T17:20:00+05:30",
        end_iso="2026-12-12T19:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-bom-out",
        expected_version=1,
    )
    pay_bom_out = await mcp_initiate_payment(ctx, "trip-bom-ret", out_opt["option_id"], idempotency_key="pay-bom-out")
    await submit_oob_payment(db, pay_bom_out["payment_intent_id"], pin="1234", payment_method="UPI")
    await mcp_commit_hold(ctx, "trip-bom-ret", out_opt["option_id"], "commit-bom-out", expected_version=2)

    # Search return BOM -> BLR on Dec 16 afternoon and hold IX-415
    ret_search = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-bom-ret",
        category="FLIGHT",
        destination="BLR",
        origin="BOM",
        start_iso="2026-12-16T12:00:00+05:30",
        end_iso="2026-12-16T17:00:00+05:30",
    )
    assert all(
        o["origin_airport_code"] == "BOM"
        and o["destination_airport_code"] == "BLR"
        and o["route_tag"].startswith("BOM:BLR:2026-12-16:")
        for o in ret_search["options"]
    )
    ix415_ret = next(
        f for f in get_flights("BLR", origin="BOM", departure_date="2026-12-16")
        if f["flight_number"] == "IX-415"
    )
    assert ix415_ret["item_id"] == "FLI:BOM:BLR:2026-12-16:IX-415"

    # 1. Hold via route-bound item_id (even without optional origin/destination args)
    ret_hold = await mcp_hold_option(
        ctx,
        trip_id="trip-bom-ret",
        item_id=ix415_ret["item_id"],
        category="FLIGHT",
        title=ix415_ret["title"],
        price_paise=ix415_ret["price_paise"],
        cancel_fee_bps=ix415_ret["cancel_fee_bps"],
        start_iso="2026-12-16T16:00:00+05:30",
        end_iso="2026-12-16T17:50:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-bom-ret",
        expected_version=3,
    )
    assert ret_hold["origin_airport_code"] == "BOM"
    assert ret_hold["destination_airport_code"] == "BLR"
    assert ret_hold["route_tag"].startswith("BOM:BLR:")
    assert ret_hold["route_tag"] == "BOM:BLR:2026-12-16:IX-415"
    assert ret_hold["origin_airport"] == "BOM (Chhatrapati Shivaji)"
    assert ret_hold["destination_airport"] == "BLR (Kempegowda)"
    assert ret_hold["item"]["item_id"] != out_hold["item"]["item_id"]

    # 2. Hold return flight via custom item_id without origin/destination args (prior outbound leg infers return BOM -> BLR)
    ret_custom = await mcp_hold_option(
        ctx,
        trip_id="trip-bom-ret",
        item_id="custom-ret-ix415",
        category="FLIGHT",
        title=ix415_ret["title"],
        price_paise=ix415_ret["price_paise"],
        cancel_fee_bps=ix415_ret["cancel_fee_bps"],
        start_iso="2026-12-16T16:00:00+05:30",
        end_iso="2026-12-16T17:50:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-bom-ret-custom",
        expected_version=4,
    )
    assert ret_custom["origin_airport_code"] == "BOM"
    assert ret_custom["destination_airport_code"] == "BLR"
    assert ret_custom["route_tag"] == "BOM:BLR:2026-12-16:IX-415"

    state = await mcp_get_itinerary_and_ledger(ctx, "trip-bom-ret")
    by_id = {it["item_id"]: json.loads(it["metadata_json"]) for it in state["items"]}
    assert by_id[out_opt["option_id"]]["origin_airport_code"] == "BLR"
    assert by_id[out_opt["option_id"]]["destination_airport_code"] == "BOM"
    assert by_id[ix415_ret["item_id"]]["origin_airport_code"] == "BOM"
    assert by_id[ix415_ret["item_id"]]["destination_airport_code"] == "BLR"
    assert by_id[ix415_ret["item_id"]]["route_tag"].startswith("BOM:BLR:")
    assert by_id["custom-ret-ix415"]["origin_airport_code"] == "BOM"
    assert by_id["custom-ret-ix415"]["destination_airport_code"] == "BLR"
    assert by_id["custom-ret-ix415"]["route_tag"].startswith("BOM:BLR:")


@pytest.mark.asyncio
async def test_mcp_search_and_hold_bom_blr_balanced_and_convenience_plus_goa_airports(db):
    """Holding balanced/convenience from BOM->BLR on 2026-12-16 keeps BOM->BLR and differentiates GOI vs GOX."""
    from types import SimpleNamespace
    from backend.mcp_server import (
        AppContext,
        create_trip as mcp_create_trip,
        hold_option as mcp_hold_option,
        search_top_three_options as mcp_search_top_three_options,
    )

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-bom-r3", "Mumbai", 15_000_000, "init-bom-r3")

    ret_res = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-bom-r3",
        category="FLIGHT",
        destination="BLR",
        origin="BOM",
        start_iso="2026-12-16T00:00:00+05:30",
        end_iso="2026-12-16T23:59:00+05:30",
    )
    assert len(ret_res["options"]) == 3
    for idx, arch in enumerate(("balanced", "convenience"), start=1):
        picked = next(o for o in ret_res["options"] if o["archetype"] == arch)
        assert picked["origin_airport_code"] == "BOM"
        assert picked["destination_airport_code"] == "BLR"
        held = await mcp_hold_option(
            ctx,
            trip_id="trip-bom-r3",
            item_id=picked["option_id"],
            category="FLIGHT",
            title=picked["title"],
            price_paise=picked["total_price_paise"],
            cancel_fee_bps=picked["cancel_fee_bps"],
            start_iso="2026-12-16T14:40:00+05:30",
            end_iso="2026-12-16T16:20:00+05:30",
            ttl_seconds=300,
            idempotency_key=f"hold-bom-r3-{arch}",
            expected_version=idx,
        )
        assert held["origin_airport_code"] == "BOM"
        assert held["destination_airport_code"] == "BLR"
        assert held["item"]["metadata"]["origin_airport_code"] == "BOM"
        assert held["item"]["metadata"]["destination_airport_code"] == "BLR"

    # Explicit differentiation between GOI (Dabolim - South Goa) and GOX (Mopa - North Goa)
    goi = get_flights("GOI", origin="BLR")[0]
    gox = get_flights("GOX", origin="BLR")[0]
    assert goi["destination_airport"] == "GOI (Dabolim - South Goa)"
    assert gox["destination_airport"] == "GOX (Mopa - North Goa)"
    assert goi["item_id"] != gox["item_id"]


@pytest.mark.asyncio
async def test_mode_time_window_gaps_and_graceful_fallback(db):
    """Verify intentional mode time-window gaps relax gracefully with exact metadata and alternative modes."""
    from types import SimpleNamespace
    from backend.mcp_server import (
        AppContext,
        create_trip as mcp_create_trip,
        search_top_three_options as mcp_search_top_three_options,
    )

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-gap-check", "Goa", 15_000_000, "init-gap-check")

    # 1. flight + late_night -> exact_time_match == False, 3 fallback flights, alternative_modes_in_window == ["train", "bus"]
    fli_late = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-gap-check",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T00:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
        time_window="late_night",
    )
    assert fli_late["exact_time_match"] is False
    assert len(fli_late["options"]) == 3
    assert fli_late["alternative_modes_in_window"] == ["train", "bus"]
    assert "No flight departures in the late_night window on 2026-12-13" in fli_late["fallback_reason"]
    for opt in fli_late["options"]:
        assert opt["item_id"].startswith("FLI:BLR:")
        assert opt["total_price_paise"] % 100 == 0

    # 2. train + afternoon -> exact_time_match == False, 3 fallback trains, alternative_modes_in_window == ["flight", "bus"]
    trn_aft = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-gap-check",
        category="TRAIN",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T00:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
        time_window="afternoon",
    )
    assert trn_aft["exact_time_match"] is False
    assert len(trn_aft["options"]) == 3
    assert trn_aft["alternative_modes_in_window"] == ["flight", "bus"]
    assert "No train departures in the afternoon window on 2026-12-13" in trn_aft["fallback_reason"]
    for opt in trn_aft["options"]:
        assert opt["item_id"].startswith("TRN:BLR:GOA:2026-12-13:")
        assert opt["total_price_paise"] % 100 == 0

    # 3. bus + morning -> exact_time_match == False, 3 fallback buses, alternative_modes_in_window == ["flight", "train"]
    bus_morn = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-gap-check",
        category="BUS",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T00:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
        time_window="morning",
    )
    assert bus_morn["exact_time_match"] is False
    assert len(bus_morn["options"]) == 3
    assert bus_morn["alternative_modes_in_window"] == ["flight", "train"]
    assert "No bus departures in the morning window on 2026-12-13" in bus_morn["fallback_reason"]
    for opt in bus_morn["options"]:
        assert opt["item_id"].startswith("BUS:BLR:GOA:2026-12-13:")
        assert opt["total_price_paise"] % 100 == 0

    # Exact time match cases return exact_time_match == True and fallback_reason is None
    fli_morn = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-gap-check",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T00:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
        time_window="morning",
    )
    assert fli_morn["exact_time_match"] is True
    assert fli_morn["fallback_reason"] is None
    assert len(fli_morn["options"]) == 3


@pytest.mark.asyncio
async def test_hero_iata_codes_and_unlisted_city_pair_deterministic(db):
    """Verify all 12 hero city IATA codes and deterministic integer-paise fallback for unlisted cities (Hyderabad -> Udaipur)."""
    from types import SimpleNamespace
    from backend.mcp_server import (
        AppContext,
        create_trip as mcp_create_trip,
        search_top_three_options as mcp_search_top_three_options,
    )

    expected_iata = {
        "Bengaluru": "BLR",
        "Mumbai": "BOM",
        "Dabolim": "GOI",
        "Mopa": "GOX",
        "Coimbatore": "CJB",
        "Delhi": "DEL",
        "Jaipur": "JAI",
        "Hyderabad": "HYD",
        "Kochi": "COK",
        "Chennai": "MAA",
        "Kolkata": "CCU",
        "Pune": "PNQ",
        "Ahmedabad": "AMD",
    }
    for city, code in expected_iata.items():
        assert normalize_airport_code(city) == code

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-udaipur", "Udaipur", 20_000_000, "init-udaipur")

    # Unlisted city pair Hyderabad -> Udaipur returns 3 deterministic options per mode with exact integer paise
    for mode, prefix in (("FLIGHT", "FLI"), ("TRAIN", "TRN"), ("BUS", "BUS")):
        res1 = await mcp_search_top_three_options(
            ctx,
            trip_id="trip-udaipur",
            category=mode,
            destination="Udaipur",
            origin="Hyderabad",
            start_iso="2026-12-18T00:00:00+05:30",
            end_iso="2026-12-18T23:59:00+05:30",
        )
        res2 = await mcp_search_top_three_options(
            ctx,
            trip_id="trip-udaipur",
            category=mode,
            destination="Udaipur",
            origin="Hyderabad",
            start_iso="2026-12-18T00:00:00+05:30",
            end_iso="2026-12-18T23:59:00+05:30",
        )
        assert len(res1["options"]) == 3
        assert res1["options"] == res2["options"]
        for opt in res1["options"]:
            assert type(opt["total_price_paise"]) is int
            assert opt["total_price_paise"] % 100 == 0
            assert opt["item_id"].startswith(f"{prefix}:HYD:UDA:2026-12-18:")

    # 3 hotels with pricing_basis == "total_for_all_travelers" and 3 activities for unlisted city Udaipur
    hotels = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-udaipur",
        category="HOTEL",
        destination="Udaipur",
        start_iso="2026-12-18T14:00:00+05:30",
        end_iso="2026-12-20T11:00:00+05:30",
        nights=2,
    )
    assert len(hotels["options"]) == 3
    for h in hotels["options"]:
        assert h["pricing_basis"] == "total_for_all_travelers"
        assert type(h["total_price_paise"]) is int
        assert h["total_price_paise"] % 100 == 0

    activities = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-udaipur",
        category="ACTIVITY",
        destination="Udaipur",
        start_iso="2026-12-19T00:00:00+05:30",
        end_iso="2026-12-19T23:59:00+05:30",
    )
    assert len(activities["options"]) == 3
    for a in activities["options"]:
        assert type(a["total_price_paise"]) is int
        assert a["total_price_paise"] % 100 == 0


@pytest.mark.asyncio
async def test_blr_goa_dec12_evening_returns_exact_evening_flights(db):
    """Regression test: BLR -> Goa/GOI/GOX on 2026-12-12 evening returns exact 17:00-21:59 flights, never morning 6E-101/IX-204."""
    from datetime import datetime
    from types import SimpleNamespace
    from backend.mcp_server import (
        AppContext,
        create_trip as mcp_create_trip,
        search_top_three_options as mcp_search_top_three_options,
    )

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-blr-goa-dec12-eve", "Goa", 20_000_000, "init-dec12-eve")

    # 1. Explicit time_window="evening" across Goa, GOI, and GOX
    for dest in ("Goa", "GOI", "GOX"):
        res = await mcp_search_top_three_options(
            ctx,
            trip_id="trip-blr-goa-dec12-eve",
            category="FLIGHT",
            destination=dest,
            origin="BLR",
            start_iso="2026-12-12T00:00:00+05:30",
            end_iso="2026-12-12T23:59:00+05:30",
            time_window="evening",
        )
        assert res["exact_time_match"] is True
        assert res["fallback_reason"] is None
        assert len(res["options"]) == 3
        for opt in res["options"]:
            assert opt["time_window"] == "evening"
            dep_hh = datetime.strptime(opt["departure_time"], "%I:%M %p").hour
            assert 17 <= dep_hh <= 21
            assert opt["origin_airport_code"] == "BLR"
            assert ":2026-12-12:" in opt["item_id"]

    # 2. Sub-day start_iso/end_iso (17:00..21:59) even WITHOUT explicit time_window param
    subday_res = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-blr-goa-dec12-eve",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-12T17:00:00+05:30",
        end_iso="2026-12-12T21:59:00+05:30",
    )
    assert subday_res["exact_time_match"] is True
    assert subday_res["fallback_reason"] is None
    assert len(subday_res["options"]) == 3
    for opt in subday_res["options"]:
        dep_hh = datetime.strptime(opt["departure_time"], "%I:%M %p").hour
        assert 17 <= dep_hh <= 21
        assert opt["option_id"].endswith(("AI-840", "6E-745", "6E-990", "6E-812", "AI-944", "QP-540"))


@pytest.mark.asyncio
async def test_blr_goa_dec13_early_morning_synonyms_4_travelers_and_budget_fallback(db):
    """Reproduce BLR->Goa Dec 13 with 4 travelers & 'early_morning'/'early morning' synonyms plus over-budget fallback."""
    from types import SimpleNamespace
    from backend.catalog import normalize_time_window
    from backend.mcp_server import (
        AppContext,
        add_travelers as mcp_add_travelers,
        create_trip as mcp_create_trip,
        search_top_three_options as mcp_search_top_three_options,
    )

    assert normalize_time_window("early_morning") == "morning"
    assert normalize_time_window("early morning") == "morning"
    assert normalize_time_window("dawn") == "morning"
    assert normalize_time_window("am") == "morning"
    assert normalize_time_window("midday") == "afternoon"
    assert normalize_time_window("noon") == "afternoon"
    assert normalize_time_window("mid_day") == "afternoon"
    assert normalize_time_window("sunset") == "evening"
    assert normalize_time_window("dusk") == "evening"
    assert normalize_time_window("pm") == "evening"
    assert normalize_time_window("night") == "late_night"
    assert normalize_time_window("overnight") == "late_night"
    assert normalize_time_window("midnight") == "late_night"
    assert normalize_time_window("red_eye") == "late_night"
    assert normalize_time_window("late night") == "late_night"
    assert normalize_time_window("whenever_you_feel_like") is None
    assert normalize_time_window("   ") is None
    assert normalize_time_window(None) is None

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-early-goa", "Goa", 6_000_000, "init-early-goa")
    await mcp_add_travelers(
        ctx,
        trip_id="trip-early-goa",
        travelers=[
            {"name": "Alden", "email": "alden@gmail.com", "personal_budget_cap_paise": 1_000_000},
            {"name": "Dikshit", "email": "dikshit@gmail.com"},
            {"name": "Vachan", "email": "vachan@gmail.com"},
            {"name": "Riya", "email": "riya@gmail.com"},
        ],
    )

    for tw in ("early_morning", "early morning", "morning", "invalid_synonym", None):
        res = await mcp_search_top_three_options(
            ctx,
            trip_id="trip-early-goa",
            category="FLIGHT",
            destination="Goa",
            origin="Bengaluru",
            start_iso="2026-12-13T00:00:00+05:30",
            end_iso="2026-12-13T23:59:00+05:30",
            travelers_count=4,
            time_window=tw,
        )
        assert res["exact_time_match"] is True
        assert len(res["options"]) == 3
        for opt in res["options"]:
            assert opt["origin_airport_code"] == "BLR"
            assert opt["destination_airport_code"] in ("GOI", "GOX")
            assert ":2026-12-13:" in opt["item_id"]
            if tw in ("early_morning", "early morning", "morning"):
                assert opt["time_window"] == "morning"

    # Tight budget (all options for 4 travelers exceed ₹5,000 budget) returns flagged options without raising
    await mcp_create_trip(ctx, "trip-tight-4", "Goa", 500_000, "init-tight-4")
    over_res = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-tight-4",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-13T00:00:00+05:30",
        end_iso="2026-12-13T23:59:00+05:30",
        travelers_count=4,
        time_window="early_morning",
    )
    assert over_res["budget_exceeded"] is True
    assert over_res["budget_warning"]
    assert len(over_res["options"]) == 3
    for opt in over_res["options"]:
        assert opt["within_budget"] is False
        assert opt["budget_shortfall_paise"] > 0
