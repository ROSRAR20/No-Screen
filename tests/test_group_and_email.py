"""Async pytest suite for group fairness, Hamilton split, email receipts, and MCP tools."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from backend.catalog import get_hotels
from backend.db import init_db
from backend.emailer import build_confirmation_email_message, send_confirmation_email
from backend.group import (
    add_travelers,
    compute_group_split,
    filter_group_dealbreakers,
    set_item_participants,
)
from backend.ledger import (
    LedgerError,
    cancel_item,
    commit_hold,
    create_trip,
    get_ledger_summary,
    hold_item,
    initiate_payment,
    submit_oob_payment,
)
from backend.mcp_server import (
    AppContext,
    add_travelers as mcp_add_travelers,
    commit_hold as mcp_commit_hold,
    compute_group_split as mcp_compute_group_split,
    initiate_payment as mcp_initiate_payment,
    mcp,
    prepare_confirmation_email as mcp_prepare_confirmation_email,
    reset_demo_data as mcp_reset_demo_data,
    send_confirmation_email as mcp_send_confirmation_email,
    set_category_budgets as mcp_set_category_budgets,
    set_item_participants as mcp_set_item_participants,
)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    """Create a temporary file-backed SQLite database (WAL mode enabled)."""
    db_file = tmp_path / "test_group_email.sqlite3"
    conn = await init_db(db_file)
    try:
        yield conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_group_hamilton_split_uneven_weights_opt_out_and_cancel_fee(db):
    """3 travelers (45/35/20) + 1 opt-out + cancel fee: sum(owed_paise) == net_committed_paise."""
    await create_trip(db, "trip-grp", "Goa", 5_000_000, "init-grp")

    travelers = await add_travelers(
        db,
        "trip-grp",
        [
            {"traveler_id": "t1", "name": "Asha", "email": "asha@example.com", "split_weight": 45},
            {"traveler_id": "t2", "name": "Vikram", "email": "vikram@example.com", "split_weight": 35},
            {"traveler_id": "t3", "name": "Meera", "email": "meera@example.com", "split_weight": 20},
        ],
    )
    assert len(travelers) == 3

    # Shared hotel (all 3 travelers): 1,000,001 paise -> tests exact remainder conservation
    await hold_item(
        db,
        trip_id="trip-grp",
        item_id="htl-grp",
        category="HOTEL",
        title="Saffron Courtyard Goa",
        price_paise=1_000_001,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-htl-grp",
        expected_version=1,
    )
    pay_htl = await initiate_payment(db, "trip-grp", "htl-grp", idempotency_key="pay-htl-grp")
    await submit_oob_payment(db, pay_htl["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-grp", "htl-grp", "commit-htl-grp", expected_version=2)

    # Activity where Meera (t3) opts out -> split across t1 (45) and t2 (35) only
    await hold_item(
        db,
        trip_id="trip-grp",
        item_id="act-grp",
        category="ACTIVITY",
        title="Scuba Diving",
        price_paise=450_001,
        cancel_fee_bps=0,
        start_iso="2026-12-11T09:00:00+05:30",
        end_iso="2026-12-11T12:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-act-grp",
        expected_version=3,
    )
    pay_act = await initiate_payment(db, "trip-grp", "act-grp", idempotency_key="pay-act-grp")
    await submit_oob_payment(db, pay_act["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-grp", "act-grp", "commit-act-grp", expected_version=4)
    participants = await set_item_participants(db, "act-grp", ["t1", "t2"])
    assert participants == ["t1", "t2"]

    # Cancelled activity with 10% cancel fee where only t2 & t3 participated
    await hold_item(
        db,
        trip_id="trip-grp",
        item_id="act-cancel-grp",
        category="ACTIVITY",
        title="Parasailing",
        price_paise=300_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-11T15:00:00+05:30",
        end_iso="2026-12-11T16:30:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-act-c",
        expected_version=5,
    )
    pay_act_c = await initiate_payment(db, "trip-grp", "act-cancel-grp", idempotency_key="pay-act-c")
    await submit_oob_payment(db, pay_act_c["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-grp", "act-cancel-grp", "commit-act-c", expected_version=6)
    await set_item_participants(db, "act-cancel-grp", ["t2", "t3"])
    await cancel_item(db, "trip-grp", "act-cancel-grp", "cancel-act-c", expected_version=7)

    split = await compute_group_split(db, "trip-grp")
    summary = await get_ledger_summary(db, "trip-grp")

    assert split.total_reconciled_paise == summary["net_committed_paise"]
    assert sum(t.owed_paise for t in split.travelers) == summary["net_committed_paise"]

    by_id = {t.traveler_id: t for t in split.travelers}
    # t3 opted out of act-grp, so t3 should not have act-grp in breakdown
    assert all(b["item_id"] != "act-grp" for b in by_id["t3"].breakdown)
    assert any(b["item_id"] == "act-cancel-grp" and b["charge_type"] == "CANCEL_FEE" for b in by_id["t3"].breakdown)


@pytest.mark.asyncio
async def test_filter_group_dealbreakers_personal_cap_and_preferences(db):
    """filter_group_dealbreakers drops options exceeding one traveler's cap and sets note."""
    await create_trip(db, "trip-deal", "Goa", 5_000_000, "init-deal")
    await add_travelers(
        db,
        "trip-deal",
        [
            {
                "traveler_id": "a1",
                "name": "Riya",
                "email": "riya@example.com",
                "split_weight": 1,
                "max_personal_budget_paise": 250_000,  # ₹2,500 cap per hotel stay
                "preferences": {"required_amenities": ["veg_breakfast"]},
            },
            {
                "traveler_id": "a2",
                "name": "Kabir",
                "email": "kabir@example.com",
                "split_weight": 1,
                "max_personal_budget_paise": 1_000_000,
            },
        ],
    )

    hotels = get_hotels("Goa")
    res = await filter_group_dealbreakers(db, "trip-deal", hotels, nights=2)

    assert res["dropped_count"] > 0
    assert "group fairness" in res["group_fairness_note"].lower()
    # Every surviving hotel for 2 nights split equally must cost <= 250,000 per person (<= 500,000 total)
    # and include veg_breakfast
    for opt in res["options"]:
        assert opt["price_per_night_paise"] * 2 <= 500_000
        assert "veg_breakfast" in opt["amenities"]


@pytest.mark.asyncio
async def test_send_confirmation_email_dry_run_and_mcp_tools(db, monkeypatch):
    """Two-step prepare_confirmation_email -> send_confirmation_email persists receipts and enforces token/domain checks."""
    monkeypatch.delenv("GMAIL_ADDRESS", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    monkeypatch.delenv("BREVO_API_KEY", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)

    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}

    assert "add_travelers" in by_name
    assert "compute_group_split" in by_name
    assert "prepare_confirmation_email" in by_name
    assert "send_confirmation_email" in by_name

    assert by_name["add_travelers"].annotations.read_only_hint is False
    assert by_name["add_travelers"].annotations.idempotent_hint is True
    assert by_name["compute_group_split"].annotations.read_only_hint is True
    assert by_name["prepare_confirmation_email"].annotations.read_only_hint is True
    assert by_name["send_confirmation_email"].annotations.open_world_hint is True
    assert by_name["send_confirmation_email"].annotations.idempotent_hint is True
    assert "dry_run" not in (by_name["send_confirmation_email"].input_schema.get("properties") or {})

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))

    await create_trip(db, "trip-mail", "Goa", 2_000_000, "init-mail")
    await mcp_add_travelers(
        ctx,
        trip_id="trip-mail",
        travelers=[
            {"traveler_id": "m1", "name": "Ananya", "email": "ananya@gmail.com", "split_weight": 1},
            {"traveler_id": "m2", "name": "Dev", "email": "dev@gmail.com", "split_weight": 1},
        ],
    )
    await hold_item(
        db,
        trip_id="trip-mail",
        item_id="flt-mail",
        category="FLIGHT",
        title="IndiGo 6E-101",
        price_paise=600_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-10T09:00:00+05:30",
        end_iso="2026-12-10T10:15:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-flt-mail",
        expected_version=1,
    )
    pay_mail = await initiate_payment(db, "trip-mail", "flt-mail", idempotency_key="pay-flt-mail")
    await submit_oob_payment(db, pay_mail["payment_intent_id"], pin="1234", payment_method="UPI")
    committed = await commit_hold(db, "trip-mail", "flt-mail", "commit-flt-mail", expected_version=2)
    pnr = committed["item"]["pnr"]

    split_dict = await mcp_compute_group_split(ctx, trip_id="trip-mail")
    assert split_dict["total_reconciled_paise"] == 600_000

    from mcp.server.mcpserver.exceptions import ToolError

    # Placeholder domain rejected at Step 1
    with pytest.raises(ToolError, match="Placeholder or invalid email domain"):
        await mcp_prepare_confirmation_email(
            ctx,
            trip_id="trip-mail",
            recipient_email="alden@example.com",
        )

    # Tampered/invalid token rejected at Step 2
    with pytest.raises(ToolError, match="Invalid"):
        await mcp_send_confirmation_email(
            ctx,
            trip_id="trip-mail",
            confirmation_token="bad-token",
            idempotency_key="rcpt-bad-tok",
        )

    # Step 1: prepare_confirmation_email issues confirmation_token
    prep = await mcp_prepare_confirmation_email(
        ctx,
        trip_id="trip-mail",
        recipient_email="ananya@gmail.com",
    )
    assert prep["status"] == "CONFIRMATION_REQUIRED"
    assert prep["recipient_email"] == "ananya@gmail.com"
    assert prep["confirmation_token"]

    # Step 2: send_confirmation_email verifies token and sends/persists
    receipt = await mcp_send_confirmation_email(
        ctx,
        trip_id="trip-mail",
        confirmation_token=prep["confirmation_token"],
        idempotency_key="rcpt-1",
    )
    assert receipt["receipt_id"] == "rcpt-1"
    assert receipt["delivery_status"] == "DRY_RUN"
    assert pnr in receipt["text_body"]
    assert "Trip Timeline:" in receipt["text_body"]
    assert "calendar.google.com/calendar/render" in receipt["text_body"]
    assert "₹20,000 = ₹6,000 + ₹0 + ₹14,000" in receipt["text_body"]

    ics = receipt["ics_content"]
    assert "\r\n" in ics
    assert "BEGIN:VCALENDAR\r\n" in ics
    assert "BEGIN:VEVENT\r\n" in ics
    assert f"UID:trip-mail-flt-mail@hearitpickitbookit\r\n" in ics
    assert "BEGIN:VALARM\r\n" in ics
    assert "TRIGGER:-PT2H\r\n" in ics
    assert "END:VCALENDAR\r\n" in ics

    msg = build_confirmation_email_message(
        sender_email="hipb@gmail.com",
        recipient_email="ananya@gmail.com",
        subject=receipt["subject"],
        text_body=receipt["text_body"],
        html_body=receipt["html_body"],
        ics_content=ics,
        message_id="<test@hipb.local>",
    )
    raw_mime = msg.as_string()
    assert 'Content-Type: text/calendar; charset="utf-8"; method="PUBLISH"' in raw_mime
    assert 'filename="itinerary.ics"' in raw_mime

    # Idempotent retry returns identical receipt row without duplicate insert
    retry = await send_confirmation_email(
        db,
        trip_id="trip-mail",
        recipient_email="ananya@gmail.com",
        idempotency_key="rcpt-1",
        dry_run=True,
    )
    assert retry["provider_message_id"] == receipt["provider_message_id"]

    async with db.execute("SELECT COUNT(*) FROM email_receipts WHERE trip_id = 'trip-mail'") as cur:
        assert (await cur.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_mcp_set_item_participants_by_name_and_idempotent_commit(db):
    """MCP set_item_participants supports exclude_traveler_names and commit_hold is idempotent."""
    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}
    assert "set_item_participants" in by_name
    ann = by_name["set_item_participants"].annotations
    assert ann is not None
    assert ann.read_only_hint is False
    assert ann.destructive_hint is False
    assert ann.idempotent_hint is True
    assert ann.open_world_hint is False

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))

    await create_trip(db, "trip-opt", "Goa", 3_000_000, "init-opt")
    await mcp_add_travelers(
        ctx,
        trip_id="trip-opt",
        travelers=[
            {"traveler_id": "t-alden", "name": "Alden", "email": "alden@example.com", "split_weight": 1},
            {"traveler_id": "t-riya", "name": "Riya", "email": "riya@example.com", "split_weight": 1},
            {"traveler_id": "t-kabir", "name": "Kabir", "email": "kabir@example.com", "split_weight": 1},
        ],
    )

    # Shared hotel: 600,000 -> 200,000 each
    await hold_item(
        db,
        trip_id="trip-opt",
        item_id="htl-opt",
        category="HOTEL",
        title="The Verandah Goa",
        price_paise=600_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-htl-opt",
        expected_version=1,
    )
    pay_htl_opt = await mcp_initiate_payment(ctx, "trip-opt", "htl-opt", idempotency_key="pay-htl-opt")
    await submit_oob_payment(db, pay_htl_opt["payment_intent_id"], pin="1234", payment_method="UPI")
    first_commit = await mcp_commit_hold(ctx, "trip-opt", "htl-opt", "commit-htl-opt", expected_version=2)
    second_commit = await mcp_commit_hold(ctx, "trip-opt", "htl-opt", "commit-htl-opt", expected_version=2)
    assert first_commit["item"]["pnr"] == second_commit["item"]["pnr"]
    assert second_commit["ledger"]["net_committed_paise"] == 600_000

    # Activity where Kabir opts out by name: 300,000 -> Alden & Riya pay 150,000 each
    await hold_item(
        db,
        trip_id="trip-opt",
        item_id="act-opt",
        category="ACTIVITY",
        title="Goa Street Food Trail",
        price_paise=300_000,
        cancel_fee_bps=0,
        start_iso="2026-12-11T11:30:00+05:30",
        end_iso="2026-12-11T14:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-act-opt",
        expected_version=3,
    )
    pay_act_opt = await mcp_initiate_payment(ctx, "trip-opt", "act-opt", idempotency_key="pay-act-opt")
    await submit_oob_payment(db, pay_act_opt["payment_intent_id"], pin="1234", payment_method="UPI")
    await mcp_commit_hold(ctx, "trip-opt", "act-opt", "commit-act-opt", expected_version=4)

    part_res = await mcp_set_item_participants(
        ctx,
        item_id="act-opt",
        exclude_traveler_names=["kabir"],
    )
    assert part_res["participant_ids"] == ["t-alden", "t-riya"]
    assert [t["name"] for t in part_res["excluded_travelers"]] == ["Kabir"]

    split_dict = await mcp_compute_group_split(ctx, trip_id="trip-opt")
    summary = await get_ledger_summary(db, "trip-opt")
    assert split_dict["total_reconciled_paise"] == summary["net_committed_paise"]
    assert sum(t["owed_paise"] for t in split_dict["travelers"]) == summary["net_committed_paise"]

    owed_by_id = {t["traveler_id"]: t["owed_paise"] for t in split_dict["travelers"]}
    assert owed_by_id["t-kabir"] == 200_000
    assert owed_by_id["t-alden"] == 350_000
    assert owed_by_id["t-riya"] == 350_000


@pytest.mark.asyncio
async def test_reset_demo_data_clears_trips_and_allows_fresh_trip(db):
    """MCP reset_demo_data clears all demo rows and re-initializes schema cleanly."""
    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}
    assert "reset_demo_data" in by_name
    ann = by_name["reset_demo_data"].annotations
    assert ann is not None
    assert ann.destructive_hint is True
    assert ann.idempotent_hint is True

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))

    await create_trip(db, "trip-reset-1", "Goa", 1_000_000, "init-reset-1")
    await hold_item(
        db,
        trip_id="trip-reset-1",
        item_id="flt-reset-1",
        category="FLIGHT",
        title="IndiGo 6E-101",
        price_paise=350_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T09:00:00+05:30",
        end_iso="2026-12-10T10:15:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-reset-1",
        expected_version=1,
    )

    reset_res = await mcp_reset_demo_data(ctx)
    assert reset_res["status"] == "ok"

    async with db.execute("SELECT COUNT(*) FROM trips") as cur:
        assert (await cur.fetchone())[0] == 0
    async with db.execute("SELECT COUNT(*) FROM ledger_entries") as cur:
        assert (await cur.fetchone())[0] == 0

    # Fresh trip can be created immediately with the same ID and key
    fresh = await create_trip(db, "trip-reset-1", "Jaipur", 2_000_000, "init-reset-1")
    assert fresh["destination"] == "Jaipur"
    assert fresh["itinerary_version"] == 1
    assert fresh["ledger"]["available_paise"] == 2_000_000


@pytest.mark.asyncio
async def test_cap_and_redistribute_water_filling_group_split(db):
    """compute_group_split(..., redistribute_cap_overflow=True) caps Riya at 9,000 and splits overflow."""
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))

    await create_trip(db, "trip-wf", "Goa", 5_000_000, "init-wf")
    await mcp_add_travelers(
        ctx,
        trip_id="trip-wf",
        travelers=[
            {"traveler_id": "t-alden", "name": "Alden", "email": "alden@gmail.com", "split_weight": 1},
            {
                "traveler_id": "t-riya",
                "name": "Riya",
                "email": "riya@gmail.com",
                "split_weight": 1,
                "max_personal_budget_paise": 900_000,  # ₹9,000 cap
            },
            {"traveler_id": "t-kabir", "name": "Kabir", "email": "kabir@gmail.com", "split_weight": 1},
        ],
    )

    # Book ₹30,000 (3,000,000 paise) -> initial split 10,000 each; Riya overflows by 1,000
    # Redistributing 1,000 across Alden and Kabir -> Riya=9,000, Alden=10,500, Kabir=10,500
    await hold_item(
        db,
        trip_id="trip-wf",
        item_id="htl-wf",
        category="HOTEL",
        title="Palm Grove Resort Goa",
        price_paise=3_000_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-15T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-wf",
        expected_version=1,
    )
    pay_wf = await initiate_payment(db, "trip-wf", "htl-wf", idempotency_key="pay-wf")
    await submit_oob_payment(db, pay_wf["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(db, "trip-wf", "htl-wf", "commit-wf", expected_version=2)

    split_dict = await mcp_compute_group_split(
        ctx,
        trip_id="trip-wf",
        redistribute_cap_overflow=True,
    )
    assert split_dict["total_reconciled_paise"] == 3_000_000
    assert sum(t["owed_paise"] for t in split_dict["travelers"]) == 3_000_000

    owed = {t["name"]: t["owed_paise"] for t in split_dict["travelers"]}
    assert owed == {"Riya": 900_000, "Alden": 1_050_000, "Kabir": 1_050_000}


@pytest.mark.asyncio
async def test_add_travelers_preserves_existing_personal_budget_caps(db):
    """Updating or adding travelers does not wipe another traveler's max_personal_budget_paise."""
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await create_trip(db, "trip-keep", "Goa", 5_000_000, "init-keep")

    await mcp_add_travelers(
        ctx,
        trip_id="trip-keep",
        travelers=[
            {
                "traveler_id": "t-riya",
                "name": "Riya",
                "email": "riya@gmail.com",
                "split_weight": 1,
                "max_personal_budget_paise": 900_000,
                "preferences": {"required_amenities": ["veg_breakfast"]},
            },
            {
                "traveler_id": "t-kabir",
                "name": "Kabir",
                "email": "kabir@gmail.com",
                "split_weight": 1,
            },
        ],
    )

    # Later call adds Alden and updates Riya's email without passing max_personal_budget_paise
    updated = await mcp_add_travelers(
        ctx,
        trip_id="trip-keep",
        travelers=[
            {
                "traveler_id": "t-alden",
                "name": "Alden",
                "email": "alden@gmail.com",
                "split_weight": 1,
            },
            {
                "traveler_id": "t-riya",
                "name": "Riya",
                "email": "riya.sharma@gmail.com",
                "split_weight": 1,
            },
        ],
    )
    by_id = {t["traveler_id"]: t for t in updated}
    assert len(by_id) == 3
    assert by_id["t-riya"]["email"] == "riya.sharma@gmail.com"
    assert by_id["t-riya"]["max_personal_budget_paise"] == 900_000
    assert by_id["t-riya"]["preferences"] == {"required_amenities": ["veg_breakfast"]}


@pytest.mark.asyncio
async def test_brevo_receipt_uses_clamped_personal_cap_split_on_47535_trip(db, monkeypatch):
    """Verify ₹47,535 trip across 3 travelers with Alden capped at ₹15,000 clamps split & Brevo receipts."""
    import json
    import urllib.error
    import backend.emailer as emailer_mod
    from backend.mcp_server import create_trip as mcp_create_trip, hold_option as mcp_hold_option

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
    await mcp_create_trip(ctx, "trip-47535", "Goa", 6_000_000, "init-47535")

    await mcp_add_travelers(
        ctx,
        trip_id="trip-47535",
        travelers=[
            {
                "traveler_id": "t-alden",
                "name": "Alden",
                "email": "alden@gmail.com",
                "split_weight": 1,
                "personal_budget_cap_paise": 1_500_000,
            },
            {
                "traveler_id": "t-dikshit",
                "name": "Dikshit",
                "email": "dikshit@gmail.com",
                "split_weight": 1,
            },
            {
                "traveler_id": "t-vachan",
                "name": "Vachan",
                "email": "vachan@gmail.com",
                "split_weight": 1,
            },
        ],
    )

    hold = await mcp_hold_option(
        ctx,
        trip_id="trip-47535",
        item_id="pkg-47535",
        category="HOTEL",
        title="Goa Beach Villa Bundle",
        price_paise=4_753_500,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-13T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-47535",
        expected_version=1,
    )
    pay = await mcp_initiate_payment(ctx, trip_id="trip-47535", hold_id=hold["hold_id"], idempotency_key="pay-47535")
    await submit_oob_payment(db, pay["payment_intent_id"], pin="1234", payment_method="UPI")
    await mcp_commit_hold(ctx, trip_id="trip-47535", item_id=hold["hold_id"], idempotency_key="commit-47535", expected_version=2)

    # Default compute_group_split call must automatically enforce cap clamping
    split_dict = await mcp_compute_group_split(ctx, trip_id="trip-47535")
    assert split_dict["total_reconciled_paise"] == 4_753_500
    owed = {t["name"]: t["owed_paise"] for t in split_dict["travelers"]}
    assert owed == {
        "Alden": 1_500_000,
        "Dikshit": 1_626_750,
        "Vachan": 1_626_750,
    }
    assert sum(owed.values()) == 4_753_500

    # Mock Brevo REST API dispatch & inspect actual textContent/htmlContent sent
    captured_payloads = []
    secret_key = "xkeysib-test-secret-key-99999"
    monkeypatch.setenv("BREVO_API_KEY", secret_key)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("GMAIL_ADDRESS", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)

    def fake_dispatch_brevo(url, body_bytes, headers):
        captured_payloads.append(json.loads(body_bytes.decode("utf-8")))
        return 201, json.dumps({"messageId": "<brevo-47535@brevo.test>"}).encode("utf-8")

    monkeypatch.setattr(emailer_mod, "_dispatch_brevo_sync", fake_dispatch_brevo)

    prep = await mcp_prepare_confirmation_email(
        ctx,
        trip_id="trip-47535",
        recipient_emails=["alden@gmail.com", "dikshit@gmail.com", "vachan@gmail.com"],
    )
    sent = await mcp_send_confirmation_email(
        ctx,
        trip_id="trip-47535",
        confirmation_token=prep["confirmation_token"],
        idempotency_key="rcpt-47535-brevo",
    )
    assert sent["delivery_status"] == "SENT"
    assert len(captured_payloads) == 1
    brevo_payload = captured_payloads[0]
    assert "₹15,000" in brevo_payload["textContent"]
    assert "₹16,267.50" in brevo_payload["textContent"]
    assert "₹15,845" not in brevo_payload["textContent"]
    assert "₹15,000" in brevo_payload["htmlContent"]
    assert "₹16,267.50" in brevo_payload["htmlContent"]
    assert "₹15,845" not in brevo_payload["htmlContent"]

    # Also verify RENDERED_IN_SESSION fallback redacts BREVO_API_KEY + local paths and renders clamped amounts
    def failing_dispatch_brevo(url, body_bytes, headers):
        raise urllib.error.URLError(
            f"Connection failed using {secret_key} at C:\\Users\\rosra\\No-screen\\secret.json"
        )

    monkeypatch.setattr(emailer_mod, "_dispatch_brevo_sync", failing_dispatch_brevo)
    prep_fb = await mcp_prepare_confirmation_email(
        ctx,
        trip_id="trip-47535",
        recipient_emails=["alden@gmail.com"],
    )
    fb_res = await mcp_send_confirmation_email(
        ctx,
        trip_id="trip-47535",
        confirmation_token=prep_fb["confirmation_token"],
        idempotency_key="rcpt-47535-fallback",
    )
    assert fb_res["delivery_status"] == "RENDERED_IN_SESSION"
    fb_serialized = json.dumps(fb_res)
    assert secret_key not in fb_serialized
    assert "Users\\\\rosra" not in fb_serialized
    assert "Users\\rosra" not in fb_res.get("error", "")
    assert "₹15,000" in fb_res["rendered_receipt"]
    assert "₹16,267.50" in fb_res["rendered_receipt"]
    assert "₹15,845" not in fb_res["rendered_receipt"]
