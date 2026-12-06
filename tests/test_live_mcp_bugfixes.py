"""Regression tests for live Claude MCP bug fixes: add_travelers, Dec 14 CJB flight IDs, hotel pricing_basis, and multi-recipient email."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio

from backend.catalog import get_flights, normalize_airport_code
from backend.db import init_db
from backend.ledger import submit_oob_payment
from backend.mcp_server import (
    AppContext,
    add_travelers,
    commit_hold,
    compute_group_split,
    create_trip,
    hold_option,
    initiate_payment,
    prepare_confirmation_email,
    record_rejection_note,
    search_top_three_options,
    send_confirmation_email,
)


@pytest_asyncio.fixture
async def mcp_ctx(tmp_path: Path):
    """Create an isolated SQLite WAL DB and MCP Context."""
    conn = await init_db(tmp_path / "live_bugfixes.sqlite3")
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=conn)))
    try:
        yield ctx, conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_add_travelers_without_ids_and_caps_populates_group_split_and_receipt(mcp_ctx):
    """add_travelers handles omitted traveler_id/email and populates compute_group_split & receipt text."""
    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-cjb-group", "Coimbatore", 8_000_000, "init-cjb-grp")

    added = await add_travelers(
        ctx,
        trip_id="trip-cjb-group",
        travelers=[
            {
                "name": "Alden",
                "email": "alden@gmail.com",
                "personal_budget_cap_paise": 2_000_000,
            },
            {"name": "Dikshit", "email": "dikshit@gmail.com"},
            {"name": "Vachan"},
        ],
    )
    assert len(added) == 3
    by_name = {t["name"]: t for t in added}
    assert by_name["Alden"]["max_personal_budget_paise"] == 2_000_000
    assert by_name["Dikshit"]["traveler_id"].startswith("trav-")
    assert by_name["Vachan"]["email"] == ""

    hold = await hold_option(
        ctx,
        trip_id="trip-cjb-group",
        item_id="htl-cjb-1",
        category="HOTEL",
        title="The Residency Towers Coimbatore",
        price_paise=6_900_000,
        cancel_fee_bps=0,
        start_iso="2026-12-14T14:00:00+05:30",
        end_iso="2026-12-17T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-cjb-htl-1",
        expected_version=1,
    )
    pay_cjb = await initiate_payment(ctx, "trip-cjb-group", hold["hold_id"], idempotency_key="pay-cjb-htl-1")
    await submit_oob_payment(db, pay_cjb["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(ctx, "trip-cjb-group", hold["hold_id"], "commit-cjb-htl-1", expected_version=2)

    split = await compute_group_split(
        ctx, trip_id="trip-cjb-group", redistribute_cap_overflow=True
    )
    assert split["total_reconciled_paise"] == 6_900_000
    owed = {t["name"]: t["owed_paise"] for t in split["travelers"]}
    assert owed == {"Alden": 2_000_000, "Dikshit": 2_450_000, "Vachan": 2_450_000}

    with patch.dict(os.environ, {"HIPB_MOCK_EMAIL": "1"}):
        rcpt = await send_confirmation_email(
            ctx,
            trip_id="trip-cjb-group",
            recipient_emails=["alden@gmail.com"],
            idempotency_key="rcpt-cjb-grp-1",
        )
    assert "Single traveler (no group split configured)" not in rcpt["text_body"]
    assert "Alden" in rcpt["text_body"]
    assert "Dikshit" in rcpt["text_body"]
    assert "Vachan" in rcpt["text_body"]


@pytest.mark.asyncio
async def test_coimbatore_cjb_dec14_dates_evening_slot_and_hotel_pricing_basis(mcp_ctx):
    """Coimbatore normalizes to CJB, Dec 14 flight IDs use 2026-12-14, 19:30 slot matches, and hotels include pricing_basis."""
    ctx, _ = mcp_ctx
    assert normalize_airport_code("Coimbatore") == "CJB"
    assert normalize_airport_code("CJB") == "CJB"
    assert normalize_airport_code("COI") == "CJB"

    cjb_flights = get_flights("Coimbatore", origin="BLR", departure_date="2026-12-14")
    assert any(f["departure_hour"] == 19.5 for f in cjb_flights)
    for flt in cjb_flights:
        assert flt["origin_airport_code"] == "BLR"
        assert flt["destination_airport_code"] == "CJB"
        assert ":2026-12-14:" in flt["item_id"]
        assert ":2026-12-14:" in flt["route_tag"]
        assert "2026-12-13" not in flt["item_id"]
        assert "COI" not in flt["item_id"]

    await create_trip(ctx, "trip-cjb-dec14", "Coimbatore", 5_000_000, "init-cjb-dec14")
    await add_travelers(
        ctx,
        "trip-cjb-dec14",
        [
            {"name": "Alden", "email": "alden@gmail.com"},
            {"name": "Dikshit", "email": "dikshit@gmail.com"},
            {"name": "Vachan", "email": "vachan@gmail.com"},
        ],
    )
    await record_rejection_note(
        ctx,
        trip_id="trip-cjb-dec14",
        category="FLIGHT",
        constraint_type="hard_filter",
        field="departure_hour",
        operator="gte",
        value=19.0,
        raw_quote="evening flights around 7:30 PM",
    )

    flight_res = await search_top_three_options(
        ctx,
        trip_id="trip-cjb-dec14",
        category="FLIGHT",
        destination="Coimbatore",
        origin="BLR",
        start_iso="2026-12-14T18:00:00+05:30",
        end_iso="2026-12-14T23:59:00+05:30",
    )
    assert len(flight_res["options"]) >= 1
    assert any("19:30" in o["title"] or "7:30 PM" in o["departure_time"] for o in flight_res["options"])
    for opt in flight_res["options"]:
        assert opt["destination_airport_code"] == "CJB"
        assert ":2026-12-14:" in opt["option_id"]
        assert ":2026-12-14:" in opt["item_id"]
        assert ":2026-12-14:" in opt["route_tag"]
        assert "COI" not in opt["option_id"]

    hotel_res = await search_top_three_options(
        ctx,
        trip_id="trip-cjb-dec14",
        category="HOTEL",
        destination="Coimbatore",
        start_iso="2026-12-14T14:00:00+05:30",
        end_iso="2026-12-16T11:00:00+05:30",
        nights=2,
    )
    assert len(hotel_res["options"]) == 3
    for hopt in hotel_res["options"]:
        assert hopt["pricing_basis"] == "total_for_all_travelers"
        assert hopt["nights"] == 2
        assert isinstance(hopt["total_price_paise"], int)


@pytest.mark.asyncio
async def test_multi_recipient_send_confirmation_email_delivery_and_fallback(mcp_ctx):
    """send_confirmation_email supports 3 recipients in both DELIVERED and RENDERED_IN_SESSION fallback."""
    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-multi-rcpt", "Coimbatore", 4_000_000, "init-multi-rcpt")
    await add_travelers(
        ctx,
        "trip-multi-rcpt",
        [
            {"name": "Alden", "email": "alden@gmail.com"},
            {"name": "Dikshit", "email": "dikshit@gmail.com"},
            {"name": "Vachan", "email": "vachan@gmail.com"},
        ],
    )
    hold = await hold_option(
        ctx,
        trip_id="trip-multi-rcpt",
        item_id="htl-multi-rcpt",
        category="HOTEL",
        title="Race Course Stay",
        price_paise=900_000,
        cancel_fee_bps=0,
        start_iso="2026-12-14T14:00:00+05:30",
        end_iso="2026-12-16T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-multi-rcpt",
        expected_version=1,
    )
    pay_rcpt = await initiate_payment(ctx, "trip-multi-rcpt", hold["hold_id"], idempotency_key="pay-multi-rcpt")
    await submit_oob_payment(db, pay_rcpt["payment_intent_id"], pin="1234", payment_method="UPI")
    await commit_hold(ctx, "trip-multi-rcpt", hold["hold_id"], "commit-multi-rcpt", expected_version=2)

    all_three = ["alden@gmail.com", "dikshit@gmail.com", "vachan@gmail.com"]
    prep = await prepare_confirmation_email(
        ctx, trip_id="trip-multi-rcpt", recipient_emails=all_three
    )
    assert prep["recipient_emails"] == all_three

    # 1. Blocked network -> RENDERED_IN_SESSION listing all 3 intended recipients
    with patch.dict(os.environ, {"BREVO_API_KEY": "", "RESEND_API_KEY": "re_test_12345", "HIPB_MOCK_EMAIL": "0"}):
        with patch("urllib.request.urlopen", side_effect=OSError(101, "Network is unreachable")):
            fallback_res = await send_confirmation_email(
                ctx,
                trip_id="trip-multi-rcpt",
                confirmation_token=prep["confirmation_token"],
                idempotency_key="rcpt-multi-fallback",
            )
    assert fallback_res["delivery_status"] == "RENDERED_IN_SESSION"
    assert fallback_res["recipients"] == all_three
    assert fallback_res["intended_recipients"] == all_three
    assert all(addr in fallback_res["notice"] for addr in all_three)
    assert fallback_res["rendered_receipt"]
    assert "BEGIN:VCALENDAR" in fallback_res["ics_calendar"]

    # 2. Successful HTTPS dispatch sends to all 3 addresses via Resend API
    mock_resp = MagicMock()
    mock_resp.status = 201
    mock_resp.read.return_value = b'{"id": "re_multi_321"}'
    with patch.dict(os.environ, {"BREVO_API_KEY": "", "RESEND_API_KEY": "re_test_12345", "HIPB_MOCK_EMAIL": "0"}):
        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
            ok_res = await send_confirmation_email(
                ctx,
                trip_id="trip-multi-rcpt",
                recipient_emails=all_three,
                idempotency_key="rcpt-multi-live",
            )
    assert ok_res["delivery_status"] == "DELIVERED"
    assert ok_res["recipients"] == all_three
    sent_payload = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
    assert sent_payload["to"] == all_three
    assert isinstance(io.StringIO(ok_res["ics_content"]).getvalue(), str)

    # 3. Backward compatible single to_email string parameter still works
    with patch.dict(os.environ, {"HIPB_MOCK_EMAIL": "1"}):
        single_res = await send_confirmation_email(
            ctx,
            trip_id="trip-multi-rcpt",
            to_email="alden@gmail.com",
            idempotency_key="rcpt-single-compat",
        )
    assert single_res["delivery_status"] == "MOCKED_SENT"
    assert single_res["recipients"] == ["alden@gmail.com"]
