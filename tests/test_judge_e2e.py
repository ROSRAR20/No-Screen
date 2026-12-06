"""Full SEED Hackathon 'No Screens' judge-simulation end-to-end integration test."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from backend.catalog import get_flights
from backend.db import init_db
from backend.ledger import submit_oob_payment
from backend.mcp_server import (
    AppContext,
    add_travelers as mcp_add_travelers,
    apply_itinerary_change as mcp_apply_itinerary_change,
    cancel_itinerary_item as mcp_cancel_itinerary_item,
    commit_hold as mcp_commit_hold,
    compute_group_split as mcp_compute_group_split,
    create_trip as mcp_create_trip,
    get_itinerary_and_ledger as mcp_get_itinerary_and_ledger,
    hold_option as mcp_hold_option,
    initiate_payment as mcp_initiate_payment,
    preview_itinerary_change as mcp_preview_itinerary_change,
    record_rejection_note as mcp_record_rejection_note,
    reset_demo_data as mcp_reset_demo_data,
    search_top_three_options as mcp_search_top_three_options,
    set_item_participants as mcp_set_item_participants,
)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    """Create a temporary file-backed SQLite database (WAL mode enabled)."""
    db_file = tmp_path / "judge_e2e.sqlite3"
    conn = await init_db(db_file)
    try:
        yield conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_judge_full_e2e_simulation(db):
    """Simulate the complete SEED Hackathon judge evaluation flow end-to-end."""
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))

    # 1. create_trip (₹50,000) + add_travelers (Alden capped at ₹10,000, Vachan, Dixit)
    trip_res = await mcp_create_trip(
        ctx,
        trip_id="trip-judge-goa",
        destination="Goa",
        budget_paise=5_000_000,
        idempotency_key="judge-init-1",
    )
    assert trip_res["itinerary_version"] == 1
    assert trip_res["ledger"]["available_paise"] == 5_000_000

    travelers = await mcp_add_travelers(
        ctx,
        trip_id="trip-judge-goa",
        travelers=[
            {
                "traveler_id": "t-alden",
                "name": "Alden",
                "email": "alden@gmail.com",
                "split_weight": 1,
                "max_personal_budget_paise": 1_000_000,
            },
            {
                "traveler_id": "t-vachan",
                "name": "Vachan",
                "email": "vachan@gmail.com",
                "split_weight": 1,
            },
            {
                "traveler_id": "t-dixit",
                "name": "Dixit",
                "email": "dixit@gmail.com",
                "split_weight": 1,
            },
        ],
    )
    assert len(travelers) == 3

    # 2. record_rejection_note (< 8:00 AM) -> search_top_three_options (auto 3-traveler pricing)
    await mcp_record_rejection_note(
        ctx,
        trip_id="trip-judge-goa",
        category="FLIGHT",
        constraint_type="hard_filter",
        field="departure_hour",
        operator="gte",
        value=8.0,
        raw_quote="no flights before 8:00 AM",
    )
    search_res = await mcp_search_top_three_options(
        ctx,
        trip_id="trip-judge-goa",
        category="FLIGHT",
        destination="Goa",
        origin="BLR",
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-10T23:59:00+05:30",
    )
    flights_by_id = {f["option_id"]: f for f in get_flights("Goa", origin="BLR", departure_date="2026-12-10")}
    assert len(search_res["options"]) == 3
    for opt in search_res["options"]:
        raw = flights_by_id[opt["option_id"]]
        assert raw["departure_hour"] >= 8.0
        assert opt["total_price_paise"] == raw["price_paise"] * 3

    chosen_flight = search_res["options"][0]

    # 3. hold_option + commit_hold on Flight, Hotel (14:00/11:00 normalization), and Activity
    flt_hold = await mcp_hold_option(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-flt-1",
        category="FLIGHT",
        title=chosen_flight["title"],
        price_paise=chosen_flight["total_price_paise"],
        cancel_fee_bps=chosen_flight["cancel_fee_bps"],
        start_iso="2026-12-10T08:30:00+05:30",
        end_iso="2026-12-10T11:20:00+05:30",
        ttl_seconds=300,
        idempotency_key="judge-hold-flt",
        expected_version=1,
    )
    assert flt_hold["itinerary_version"] == 2
    pay_flt = await mcp_initiate_payment(ctx, "trip-judge-goa", "judge-flt-1", idempotency_key="judge-pay-flt")
    await submit_oob_payment(db, pay_flt["payment_intent_id"], pin="1234", payment_method="UPI")
    flt_commit = await mcp_commit_hold(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-flt-1",
        idempotency_key="judge-commit-flt",
        expected_version=2,
    )
    assert flt_commit["item"]["status"] == "CONFIRMED"
    assert flt_commit["item"]["pnr"].startswith("HIPB-FLI-")
    assert flt_commit["itinerary_version"] == 3

    htl_hold = await mcp_hold_option(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-htl-1",
        category="HOTEL",
        title="Saffron Courtyard Goa",
        price_paise=1_500_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T00:00:00+05:30",
        end_iso="2026-12-12T23:59:00+05:30",
        ttl_seconds=300,
        idempotency_key="judge-hold-htl",
        expected_version=3,
    )
    assert htl_hold["item"]["start_iso"] == "2026-12-10T14:00:00+05:30"
    assert htl_hold["item"]["end_iso"] == "2026-12-12T11:00:00+05:30"
    pay_htl = await mcp_initiate_payment(ctx, "trip-judge-goa", "judge-htl-1", idempotency_key="judge-pay-htl")
    await submit_oob_payment(db, pay_htl["payment_intent_id"], pin="1234", payment_method="CARD")
    htl_commit = await mcp_commit_hold(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-htl-1",
        idempotency_key="judge-commit-htl",
        expected_version=4,
    )
    assert htl_commit["item"]["status"] == "CONFIRMED"
    assert htl_commit["itinerary_version"] == 5

    act_hold = await mcp_hold_option(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-act-1",
        category="ACTIVITY",
        title="Goa Street Food Trail",
        price_paise=300_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-11T09:00:00+05:30",
        end_iso="2026-12-11T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="judge-hold-act",
        expected_version=5,
    )
    assert act_hold["itinerary_version"] == 6
    pay_act = await mcp_initiate_payment(ctx, "trip-judge-goa", "judge-act-1", idempotency_key="judge-pay-act")
    await submit_oob_payment(db, pay_act["payment_intent_id"], pin="1234", payment_method="NETBANKING")
    act_commit = await mcp_commit_hold(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-act-1",
        idempotency_key="judge-commit-act",
        expected_version=6,
    )
    assert act_commit["item"]["status"] == "CONFIRMED"
    assert act_commit["itinerary_version"] == 7

    # 4. set_item_participants excluding Dixit from the Activity
    part_res = await mcp_set_item_participants(
        ctx,
        item_id="judge-act-1",
        exclude_traveler_names=["Dixit"],
    )
    assert part_res["participant_ids"] == ["t-alden", "t-vachan"]
    assert [t["name"] for t in part_res["excluded_travelers"]] == ["Dixit"]

    # 5. preview_itinerary_change -> apply_itinerary_change on Flight (fare delta + fee + warnings)
    old_flight_price = chosen_flight["total_price_paise"]
    new_flight_price = 1_800_000
    expected_delta = new_flight_price - old_flight_price
    expected_fee = (old_flight_price * chosen_flight["cancel_fee_bps"] + 5000) // 10000

    preview = await mcp_preview_itinerary_change(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-flt-1",
        new_start_iso="2026-12-11T08:00:00+05:30",
        new_end_iso="2026-12-11T10:30:00+05:30",
        new_price_paise=new_flight_price,
    )
    assert preview["price_delta_paise"] == expected_delta
    assert preview["change_fee_paise"] == expected_fee
    assert preview["preview_hash"]
    assert any("activity_buffer_violation" in w for w in preview["affected_items"])
    assert any("hotel_window_mismatch" in w for w in preview["affected_items"])

    applied = await mcp_apply_itinerary_change(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-flt-1",
        preview_hash=preview["preview_hash"],
        idempotency_key="judge-apply-flt",
        expected_version=preview["expected_version"],
        new_start_iso="2026-12-11T08:00:00+05:30",
        new_end_iso="2026-12-11T10:30:00+05:30",
        new_price_paise=new_flight_price,
        new_title="Air India AI-901",
    )
    assert applied["item"]["status"] == "MODIFIED"
    assert applied["itinerary_version"] == 8

    # 6. compute_group_split(redistribute_cap_overflow=True)
    split = await mcp_compute_group_split(
        ctx,
        trip_id="trip-judge-goa",
        redistribute_cap_overflow=True,
    )
    owed_by_name = {t["name"]: t["owed_paise"] for t in split["travelers"]}
    assert owed_by_name["Alden"] <= 1_000_000
    assert owed_by_name["Alden"] == 1_000_000
    assert owed_by_name["Vachan"] > 1_000_000
    assert owed_by_name["Dixit"] > 1_000_000
    assert sum(owed_by_name.values()) == applied["ledger"]["net_committed_paise"]
    assert split["total_reconciled_paise"] == applied["ledger"]["net_committed_paise"]

    # 7. cancel_itinerary_item on Activity -> paired CANCEL_REFUND + CANCEL_FEE + conservation
    cancelled = await mcp_cancel_itinerary_item(
        ctx,
        trip_id="trip-judge-goa",
        item_id="judge-act-1",
        idempotency_key="judge-cancel-act",
        expected_version=8,
    )
    assert cancelled["item"]["status"] == "CANCELLED"
    ledger = cancelled["ledger"]
    assert (
        ledger["budget_paise"]
        == ledger["net_committed_paise"] + ledger["active_holds_paise"] + ledger["available_paise"]
    )
    assert ledger["net_committed_paise"] == new_flight_price + expected_fee + 1_500_000 + 30_000

    async with db.execute(
        "SELECT entry_type, amount_paise FROM ledger_entries "
        "WHERE item_id = 'judge-act-1' AND entry_type IN ('CANCEL_REFUND', 'CANCEL_FEE') "
        "ORDER BY entry_id ASC"
    ) as cur:
        cancel_rows = [(r["entry_type"], r["amount_paise"]) for r in await cur.fetchall()]
    assert cancel_rows == [("CANCEL_REFUND", 300_000), ("CANCEL_FEE", 30_000)]

    state = await mcp_get_itinerary_and_ledger(ctx, "trip-judge-goa")
    assert state["itinerary_version"] == 9
    assert len(state["items"]) == 3

    # 8. reset_demo_data -> verify all tables wiped cleanly
    reset_res = await mcp_reset_demo_data(ctx)
    assert reset_res["status"] == "ok"

    for table in (
        "trips",
        "itinerary_items",
        "ledger_entries",
        "rejection_notes",
        "travelers",
        "item_participants",
        "email_receipts",
        "category_budgets",
    ):
        async with db.execute(f"SELECT COUNT(*) FROM {table}") as cur:
            assert (await cur.fetchone())[0] == 0
