"""Async pytest suite for the Rule-of-Three decision engine and rejection notes."""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from backend.catalog import get_activities, get_flights, get_hotels
from backend.db import init_db
from backend.decision import (
    NoFeasibleOptionsError,
    get_rejection_notes,
    record_rejection_note,
    search_top_three_options,
)
from backend.group import add_travelers
from backend.ledger import (
    commit_hold,
    create_trip,
    hold_item,
    initiate_payment,
    set_category_budgets,
    submit_oob_payment,
)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    """Create a temporary file-backed SQLite database (WAL mode enabled)."""
    db_file = tmp_path / "test_decision.sqlite3"
    conn = await init_db(db_file)
    try:
        yield conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_rule_of_three_distinct_archetypes_and_spoken_summary(db):
    """Rule-of-Three returns <= 3 distinct archetypes with <35 word spoken summaries."""
    await create_trip(db, "trip-r3", "Goa", 5_000_000, "init-r3")

    res = await search_top_three_options(
        db,
        trip_id="trip-r3",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
        travelers_count=2,
        prefer_nonstop=True,
    )

    assert res.screened_count >= 10
    assert len(res.options) == 3
    option_ids = [o.option_id for o in res.options]
    assert len(set(option_ids)) == 3
    assert [o.archetype for o in res.options] == ["best_value", "balanced", "convenience"]

    for opt in res.options:
        assert len(opt.spoken_summary.split()) < 35
        assert opt.tradeoff_vs_cheapest
        assert ".00" not in opt.spoken_summary
        assert (" AM" in opt.spoken_summary) or (" PM" in opt.spoken_summary)


@pytest.mark.asyncio
async def test_budget_ceiling_and_shortfall_paise(db):
    """Options above available_paise are filtered; zero survivors raises NoFeasibleOptionsError with exact shortfall."""
    # Cheapest BLR->GOA flight is 420,000 * 0.78 = 327,600 paise
    flights = get_flights("Goa", origin="BLR")
    cheapest_flight = min(f["price_paise"] for f in flights)

    # Set budget 10,000 paise below cheapest flight
    budget = cheapest_flight - 10_000
    await create_trip(db, "trip-low", "Goa", budget, "init-low")

    with pytest.raises(NoFeasibleOptionsError) as exc_info:
        await search_top_three_options(
            db,
            trip_id="trip-low",
            category="FLIGHT",
            destination="Goa",
            origin="BLR",
            start_iso="2026-12-10T00:00:00+05:30",
            end_iso="2026-12-10T23:59:00+05:30",
        )

    assert exc_info.value.shortfall_paise == 10_000
    assert exc_info.value.screened_count == len(flights)
    assert any("exceeded remaining budget" in reason for reason in exc_info.value.dropped_reasons)


@pytest.mark.asyncio
async def test_persistent_hard_filter_rejection_notes(db):
    """Persistent hard_filter notes exclude matching flights and hostels across searches."""
    await create_trip(db, "trip-rej", "Goa", 5_000_000, "init-rej")

    await record_rejection_note(
        db,
        trip_id="trip-rej",
        category="FLIGHT",
        constraint_type="hard_filter",
        field="departure_hour",
        operator="gte",
        value=8.0,
        raw_quote="no flights before 8 AM",
    )
    await record_rejection_note(
        db,
        trip_id="trip-rej",
        category="HOTEL",
        constraint_type="hard_filter",
        field="property_type",
        operator="neq",
        value="hostel",
        raw_quote="no hostels",
    )

    flight_notes = await get_rejection_notes(db, "trip-rej", "FLIGHT")
    assert len(flight_notes) == 1
    assert flight_notes[0]["raw_quote"] == "no flights before 8 AM"

    flight_res = await search_top_three_options(
        db,
        trip_id="trip-rej",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
    )
    flights_by_id = {f["option_id"]: f for f in get_flights("Goa", origin="BLR", departure_date="2026-12-10")}
    for opt in flight_res.options:
        assert flights_by_id[opt.option_id]["departure_hour"] >= 8.0
    assert "no flights before 8 AM" in flight_res.honored_rejection_notes
    assert any("no flights before 8 AM" in s for s in flight_res.dropped_summary)

    hotel_res = await search_top_three_options(
        db,
        trip_id="trip-rej",
        category="HOTEL",
        destination="Goa",
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        nights=2,
    )
    hotels_by_id = {h["option_id"]: h for h in get_hotels("Goa")}
    for opt in hotel_res.options:
        assert hotels_by_id[opt.option_id]["property_type"] != "hostel"
    assert "no hostels" in hotel_res.honored_rejection_notes


@pytest.mark.asyncio
async def test_soft_penalty_lowers_balanced_score_without_excluding(db):
    """soft_penalty lowers an option's balanced score without hard-filtering it."""
    await create_trip(db, "trip-soft", "Jaipur", 5_000_000, "init-soft")

    baseline = await search_top_three_options(
        db,
        trip_id="trip-soft",
        category="HOTEL",
        destination="Jaipur",
        start_iso="2026-12-12T14:00:00+05:30",
        end_iso="2026-12-14T11:00:00+05:30",
        nights=2,
    )
    baseline_balanced = next(o for o in baseline.options if o.archetype == "balanced")

    # Penalize hotels without a pool (baseline balanced hotel is typically boutique without pool)
    await record_rejection_note(
        db,
        trip_id="trip-soft",
        category="HOTEL",
        constraint_type="soft_penalty",
        field="amenities",
        operator="contains",
        value="pool",
        raw_quote="prefer a hotel with a pool",
    )

    penalized = await search_top_three_options(
        db,
        trip_id="trip-soft",
        category="HOTEL",
        destination="Jaipur",
        start_iso="2026-12-12T14:00:00+05:30",
        end_iso="2026-12-14T11:00:00+05:30",
        nights=2,
    )
    penalized_balanced = next(o for o in penalized.options if o.archetype == "balanced")
    hotels_by_id = {h["option_id"]: h for h in get_hotels("Jaipur")}

    assert "prefer a hotel with a pool" in penalized.honored_rejection_notes
    # Cheapest option (no pool) is NOT hard-excluded
    assert penalized.options[0].option_id == baseline.options[0].option_id
    # Balanced pick shifts to an option with a pool
    assert "pool" in hotels_by_id[penalized_balanced.option_id]["amenities"]
    assert penalized_balanced.option_id != baseline_balanced.option_id


@pytest.mark.asyncio
async def test_activity_time_overlap_filter(db):
    """Activities overlapping an already-confirmed activity in itinerary_items are excluded."""
    await create_trip(db, "trip-act", "Kochi", 3_000_000, "init-act")

    # Book an activity from 09:00 to 12:30 on 2026-12-15
    await hold_item(
        db,
        trip_id="trip-act",
        item_id="booked-act-1",
        category="ACTIVITY",
        title="Existing Morning Tour",
        price_paise=100_000,
        cancel_fee_bps=0,
        start_iso="2026-12-15T09:00:00+05:30",
        end_iso="2026-12-15T12:30:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-act-1",
        expected_version=1,
    )
    pay_act = await initiate_payment(db, "trip-act", "booked-act-1", idempotency_key="pay-act-1")
    await submit_oob_payment(db, pay_act["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(
        db,
        trip_id="trip-act",
        item_id="booked-act-1",
        idempotency_key="commit-act-1",
        expected_version=2,
    )

    res = await search_top_three_options(
        db,
        trip_id="trip-act",
        category="ACTIVITY",
        destination="Kochi",
        start_iso="2026-12-15T00:00:00+05:30",
        end_iso="2026-12-15T23:59:00+05:30",
    )

    assert any("overlapped existing itinerary" in s for s in res.dropped_summary)
    # None of the overlapping morning activities (08:00-11:00, 09:00-11:00, 10:00-13:30, 11:30-14:00) should be returned
    returned_ids = {o.option_id for o in res.options}
    assert returned_ids.isdisjoint({"ACT-COK-01", "ACT-COK-02", "ACT-COK-03", "ACT-COK-06"})


@pytest.mark.asyncio
async def test_route_alias_and_category_normalization_and_fallback(db):
    """Mixed-case city/category aliases and unseeded routes both return 3 feasible options."""
    await create_trip(db, "trip-alias", "Goa", 10_000_000, "init-alias")

    res_full = await search_top_three_options(
        db,
        trip_id="trip-alias",
        category="flight",
        destination="Goa",
        origin="Bengaluru",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
        travelers_count=2,
    )
    res_codes = await search_top_three_options(
        db,
        trip_id="trip-alias",
        category="FLIGHTS",
        destination="GOA",
        origin="BLR",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
        travelers_count=2,
    )
    res_paren = await search_top_three_options(
        db,
        trip_id="trip-alias",
        category="FLIGHT",
        destination="Goa",
        origin="Bengaluru (BLR)",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
        travelers_count=2,
    )

    assert len(res_full.options) == 3
    assert [o.option_id for o in res_full.options] == [o.option_id for o in res_codes.options]
    assert [o.option_id for o in res_full.options] == [o.option_id for o in res_paren.options]

    # Deterministic fallback for unseeded Indian city pair
    res_fallback = await search_top_three_options(
        db,
        trip_id="trip-alias",
        category="flights",
        destination="Udaipur",
        origin="Bombay",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
    )
    assert res_fallback.screened_count == 11
    assert len(res_fallback.options) == 3


@pytest.mark.asyncio
async def test_multimodal_train_bus_transfer_and_locality_filtering(db):
    """Verify TRAIN, BUS, TRANSFER, locality filtering, and <12 word spoken summaries."""
    await create_trip(db, "trip-multi", "Goa", 10_000_000, "init-multi")

    # 1. TRAIN & BUS on seeded route + unseeded fallback
    for cat in ("train", "bus"):
        res = await search_top_three_options(
            db,
            trip_id="trip-multi",
            category=cat,
            destination="Goa",
            origin="Bengaluru",
            start_iso="2026-12-10T00:00:00+05:30",
            end_iso="2026-12-10T23:59:00+05:30",
        )
        assert res.screened_count >= 4
        assert len(res.options) == 3
        for opt in res.options:
            assert len(opt.spoken_summary.split()) < 12
            assert (" AM" in opt.spoken_summary) or (" PM" in opt.spoken_summary)

        fb = await search_top_three_options(
            db,
            trip_id="trip-multi",
            category=cat,
            destination="Udaipur",
            origin="Mumbai",
            start_iso="2026-12-10T00:00:00+05:30",
            end_iso="2026-12-10T23:59:00+05:30",
        )
        assert fb.screened_count >= 4
        assert len(fb.options) == 3

    # 2. TRANSFER options + persistence in itinerary_items (expanded CHECK constraint)
    trf_res = await search_top_three_options(
        db,
        trip_id="trip-multi",
        category="transfer",
        destination="Goa",
        start_iso="2026-12-10T10:00:00+05:30",
        end_iso="2026-12-10T11:00:00+05:30",
    )
    assert trf_res.screened_count >= 3
    assert len(trf_res.options) == 3
    for opt in trf_res.options:
        assert len(opt.spoken_summary.split()) < 12

    picked_trf = trf_res.options[0]
    await hold_item(
        db,
        trip_id="trip-multi",
        item_id="trf-item-1",
        category="TRANSFER",
        title=picked_trf.title,
        price_paise=picked_trf.total_price_paise,
        cancel_fee_bps=picked_trf.cancel_fee_bps,
        start_iso="2026-12-10T10:00:00+05:30",
        end_iso="2026-12-10T10:45:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-trf-1",
        expected_version=1,
    )
    pay_trf = await initiate_payment(db, "trip-multi", "trf-item-1", idempotency_key="pay-trf-1")
    await submit_oob_payment(db, pay_trf["payment_intent_id"], pin="1234", payment_method="UPI")
    committed_trf = await commit_hold(db, "trip-multi", "trf-item-1", "commit-trf-1", expected_version=2)
    assert committed_trf["item"]["category"] == "TRANSFER"

    # 3. Locality field on every hotel and activity + locality hard_filter
    hotels_by_id = {h["option_id"]: h for h in get_hotels("Goa")}
    assert all("locality" in h and h["locality"] for h in hotels_by_id.values())
    acts_by_id = {a["option_id"]: a for a in get_activities("Goa")}
    assert all("locality" in a and a["locality"] for a in acts_by_id.values())

    await record_rejection_note(
        db,
        trip_id="trip-multi",
        category="HOTEL",
        constraint_type="hard_filter",
        field="locality",
        operator="eq",
        value="North Goa",
        raw_quote="North Goa only",
    )
    hotel_loc_res = await search_top_three_options(
        db,
        trip_id="trip-multi",
        category="HOTEL",
        destination="Goa",
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        nights=2,
    )
    assert len(hotel_loc_res.options) >= 1
    for opt in hotel_loc_res.options:
        h = hotels_by_id[opt.option_id]
        assert h["zone"] == "North Goa"
        assert h["locality"] in opt.spoken_summary
        assert len(opt.spoken_summary.split()) < 12


@pytest.mark.asyncio
async def test_blr_goa_flights_after_8am_and_specific_goa_locality(db):
    """Filtering BLR->GOA flights after 8 AM and Goa hotels by Panaji/Palolem works cleanly."""
    await create_trip(db, "trip-live5", "Goa", 10_000_000, "init-live5")

    await record_rejection_note(
        db,
        trip_id="trip-live5",
        category="FLIGHT",
        constraint_type="hard_filter",
        field="departure_hour",
        operator="gte",
        value=8.0,
        raw_quote="after 8 AM",
    )
    flt_res = await search_top_three_options(
        db,
        trip_id="trip-live5",
        category="FLIGHT",
        destination="Goa",
        origin="Bengaluru",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
        travelers_count=2,
    )
    flights_by_id = {f["option_id"]: f for f in get_flights("Goa", origin="BLR", departure_date="2026-12-10")}
    assert len(flt_res.options) == 3
    for opt in flt_res.options:
        assert flights_by_id[opt.option_id]["departure_hour"] >= 8.0

    # Specific neighborhood locality filter: Panaji
    await record_rejection_note(
        db,
        trip_id="trip-live5",
        category="HOTEL",
        constraint_type="hard_filter",
        field="locality",
        operator="eq",
        value="Panaji",
        raw_quote="Panaji only",
    )
    panaji_res = await search_top_three_options(
        db,
        trip_id="trip-live5",
        category="HOTEL",
        destination="Goa",
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        nights=2,
    )
    hotels_by_id = {h["option_id"]: h for h in get_hotels("Goa")}
    assert len(panaji_res.options) >= 1
    for opt in panaji_res.options:
        assert hotels_by_id[opt.option_id]["locality"] == "Panaji"

    # Specific neighborhood locality filter: Palolem
    await create_trip(db, "trip-palolem", "Goa", 10_000_000, "init-palolem")
    await record_rejection_note(
        db,
        trip_id="trip-palolem",
        category="HOTEL",
        constraint_type="hard_filter",
        field="locality",
        operator="eq",
        value="Palolem",
        raw_quote="Palolem only",
    )
    palolem_res = await search_top_three_options(
        db,
        trip_id="trip-palolem",
        category="HOTEL",
        destination="Goa",
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        nights=2,
    )
    assert len(palolem_res.options) >= 1
    for opt in palolem_res.options:
        assert hotels_by_id[opt.option_id]["locality"] == "Palolem"


@pytest.mark.asyncio
async def test_category_budgets_filter_hotels_exceeding_hotel_cap(db):
    """set_category_budgets enforces per-category rupee caps during search_top_three_options."""
    await create_trip(db, "trip-catcap", "Goa", 10_000_000, "init-catcap")

    # Cap HOTEL at ₹4,000 total (400,000 paise) for 2 nights (<= ₹2,000/night)
    res_set = await set_category_budgets(db, "trip-catcap", {"HOTEL": 4000})
    assert res_set["category_budgets_paise"]["HOTEL"] == 400_000

    res = await search_top_three_options(
        db,
        trip_id="trip-catcap",
        category="HOTEL",
        destination="Goa",
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        nights=2,
    )
    assert len(res.options) == 3
    for opt in res.options:
        assert opt.total_price_paise <= 400_000
    assert any("category budget cap" in s for s in res.dropped_summary)


@pytest.mark.asyncio
async def test_search_auto_uses_recorded_trip_traveler_count(db):
    """When travelers_count is left at default 1, search uses the trip's recorded traveler count."""
    await create_trip(db, "trip-3pax", "Goa", 10_000_000, "init-3pax")
    await add_travelers(
        db,
        "trip-3pax",
        [
            {"traveler_id": "p1", "name": "Alden", "email": "alden@gmail.com"},
            {"traveler_id": "p2", "name": "Riya", "email": "riya@gmail.com"},
            {"traveler_id": "p3", "name": "Kabir", "email": "kabir@gmail.com"},
        ],
    )

    flights_by_id = {f["option_id"]: f for f in get_flights("Goa", origin="BLR", departure_date="2026-12-10")}
    # Omit travelers_count (defaults to 1)
    res = await search_top_three_options(
        db,
        trip_id="trip-3pax",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
    )
    assert len(res.options) == 3
    for opt in res.options:
        assert opt.total_price_paise == flights_by_id[opt.option_id]["price_paise"] * 3


@pytest.mark.asyncio
async def test_return_leg_bidirectional_transport_options(db):
    """Return-leg searches (Goa -> Bengaluru) return 3 options across FLIGHT, TRAIN, and BUS."""
    await create_trip(db, "trip-ret", "Goa", 10_000_000, "init-ret")

    for cat in ("FLIGHT", "TRAIN", "BUS"):
        res = await search_top_three_options(
            db,
            trip_id="trip-ret",
            category=cat,
            destination="Bengaluru",
            origin="Goa",
            start_iso="2026-12-13T00:00:00+05:30",
            end_iso="2026-12-13T23:59:00+05:30",
        )
        assert len(res.options) == 3


@pytest.mark.asyncio
async def test_expanded_destinations_hotels_and_activities(db):
    """Expanded destinations (Mumbai, Jaipur, Kochi) return 3+ HOTEL and ACTIVITY options."""
    await create_trip(db, "trip-exp-cities", "Mumbai", 10_000_000, "init-exp-cities")

    for city in ("Mumbai", "Jaipur", "Kochi"):
        htl_res = await search_top_three_options(
            db,
            trip_id="trip-exp-cities",
            category="HOTEL",
            destination=city,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            nights=2,
        )
        assert len(htl_res.options) == 3

        act_res = await search_top_three_options(
            db,
            trip_id="trip-exp-cities",
            category="ACTIVITY",
            destination=city,
            start_iso="2026-12-11T00:00:00+05:30",
            end_iso="2026-12-11T23:59:00+05:30",
        )
        assert len(act_res.options) == 3


@pytest.mark.asyncio
async def test_expanded_time_windows_and_return_evening_slots(db):
    """Expanded catalog enforces mode-specific time-slot coverage, intentional gaps, and evening return legs."""
    from backend.catalog import classify_time_window, get_buses, get_trains

    for orig, dest in (("BLR", "GOA"), ("GOA", "BLR")):
        flights = get_flights(dest, origin=orig)
        trains = get_trains(dest, origin=orig)
        buses = get_buses(dest, origin=orig)

        assert len([o for o in flights if classify_time_window(o["departure_hour"]) == "morning"]) >= 3
        assert len([o for o in flights if classify_time_window(o["departure_hour"]) == "afternoon"]) >= 3
        assert len([o for o in flights if classify_time_window(o["departure_hour"]) == "evening"]) >= 3
        assert len([o for o in flights if classify_time_window(o["departure_hour"]) == "late_night"]) == 0

        assert len([o for o in trains if classify_time_window(o["departure_hour"]) == "morning"]) >= 3
        assert len([o for o in trains if classify_time_window(o["departure_hour"]) == "afternoon"]) == 0
        assert len([o for o in trains if classify_time_window(o["departure_hour"]) == "evening"]) >= 3
        assert len([o for o in trains if classify_time_window(o["departure_hour"]) == "late_night"]) >= 3

        assert len([o for o in buses if classify_time_window(o["departure_hour"]) == "morning"]) == 0
        assert len([o for o in buses if classify_time_window(o["departure_hour"]) == "afternoon"]) >= 3
        assert len([o for o in buses if classify_time_window(o["departure_hour"]) == "evening"]) >= 3
        assert len([o for o in buses if classify_time_window(o["departure_hour"]) == "late_night"]) >= 3

        for opts in (flights, trains, buses):
            assert all("cancel_fee_bps" in o for o in opts)

    assert len(get_hotels("Goa")) >= 15
    assert len(get_activities("Goa")) >= 15

    # Search evening return options (Goa -> Bengaluru, >= 17:00) for FLIGHT, TRAIN, BUS
    await create_trip(db, "trip-eve-ret", "Goa", 15_000_000, "init-eve-ret")
    await record_rejection_note(
        db,
        trip_id="trip-eve-ret",
        category="FLIGHT",
        constraint_type="hard_filter",
        field="departure_hour",
        operator="gte",
        value=17.0,
        raw_quote="evening flights only",
    )
    await record_rejection_note(
        db,
        trip_id="trip-eve-ret",
        category="TRAIN",
        constraint_type="hard_filter",
        field="departure_hour",
        operator="gte",
        value=17.0,
        raw_quote="evening trains only",
    )
    await record_rejection_note(
        db,
        trip_id="trip-eve-ret",
        category="BUS",
        constraint_type="hard_filter",
        field="departure_hour",
        operator="gte",
        value=17.0,
        raw_quote="evening buses only",
    )

    for cat in ("FLIGHT", "TRAIN", "BUS"):
        res = await search_top_three_options(
            db,
            trip_id="trip-eve-ret",
            category=cat,
            destination="Bengaluru",
            origin="Goa",
            start_iso="2026-12-13T17:00:00+05:30",
            end_iso="2026-12-13T23:59:00+05:30",
        )
        assert len(res.options) == 3
