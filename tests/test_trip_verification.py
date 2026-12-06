"""Unit tests for lightweight trip-scoped verification passcodes and government ID rejection."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.db import init_db
from backend.ledger import set_trip_verification_code, submit_oob_payment, verify_trip_code
from backend.mcp_server import (
    AppContext,
    _redact_sensitive_text,
    add_travelers,
    apply_itinerary_change,
    cancel_itinerary_item,
    commit_hold,
    compute_group_split,
    create_trip,
    get_itinerary_and_ledger,
    hold_option,
    initiate_payment,
    prepare_confirmation_email,
    preview_itinerary_change,
    record_rejection_note,
    search_top_three_options,
    send_confirmation_email,
    set_category_budgets,
    set_item_participants,
)


def _ctx(db):
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))


@pytest.mark.asyncio
async def test_valid_trip_verification_flow_and_no_secret_exposure(tmp_path):
    """Trip-scoped passcode protects reads/mutations/receipts and never stores or returns raw secrets."""
    db = await init_db(str(tmp_path / "verif_ok.db"))
    ctx = _ctx(db)
    code = "GOA-4829"
    try:
        created = await create_trip(
            ctx,
            "trip-ver-1",
            "Goa",
            5000000,
            "init-ver-1",
            verification_code=code,
        )
        assert created["verification_required"] is True
        assert code not in str(created)

        # DB stores salted hash only, never raw passcode
        async with db.execute(
            "SELECT trip_id, code_salt, code_hash FROM trip_verifications WHERE trip_id = ?",
            ("trip-ver-1",),
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        assert row["code_salt"]
        assert row["code_hash"] != code
        assert code not in row["code_hash"]

        # Valid passcode unlocks traveler add, hold, commit, read, split, change, and email receipt
        travelers = await add_travelers(
            ctx,
            "trip-ver-1",
            [
                {
                    "traveler_id": "t-ver-1",
                    "name": "Meera Iyer",
                    "email": "meera.iyer@gmail.com",
                    "split_weight": 1,
                    "max_personal_budget_paise": 2500000,
                }
            ],
            verification_code=code,
        )
        assert len(travelers) == 1

        held = await hold_option(
            ctx,
            trip_id="trip-ver-1",
            item_id="item-ver-1",
            category="HOTEL",
            title="Goa Lagoon Stay",
            price_paise=1200000,
            cancel_fee_bps=1000,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=600,
            idempotency_key="k-hold-ver-1",
            expected_version=1,
            verification_code=code,
        )
        assert held["hold_id"] == "item-ver-1"
        assert code not in str(held)

        pay_init = await initiate_payment(
            ctx,
            trip_id="trip-ver-1",
            hold_id="item-ver-1",
            idempotency_key="k-pay-ver-1",
            verification_code=code,
        )
        await submit_oob_payment(db, pay_init["payment_intent_id"], pin="1234", payment_method="UPI")
        committed = await commit_hold(
            ctx,
            trip_id="trip-ver-1",
            item_id="item-ver-1",
            idempotency_key="k-commit-ver-1",
            expected_version=2,
            verification_code=code,
        )
        assert committed["item"]["status"] == "CONFIRMED"

        state = await get_itinerary_and_ledger(ctx, "trip-ver-1", verification_code=code)
        assert len(state["items"]) == 1
        assert code not in str(state)

        split = await compute_group_split(ctx, "trip-ver-1", verification_code=code)
        assert split["travelers"][0]["email"] == "meera.iyer@gmail.com"

        parts = await set_item_participants(
            ctx,
            item_id="item-ver-1",
            traveler_ids=["t-ver-1"],
            verification_code=code,
        )
        assert parts["participant_ids"] == ["t-ver-1"]

        preview = await preview_itinerary_change(
            ctx,
            trip_id="trip-ver-1",
            item_id="item-ver-1",
            new_price_paise=1300000,
            verification_code=code,
        )
        applied = await apply_itinerary_change(
            ctx,
            trip_id="trip-ver-1",
            item_id="item-ver-1",
            preview_hash=preview["preview_hash"],
            idempotency_key="k-mod-ver-1",
            expected_version=3,
            new_price_paise=1300000,
            verification_code=code,
        )
        assert applied["item"]["price_paise"] == 1300000

        prep = await prepare_confirmation_email(
            ctx,
            "trip-ver-1",
            "meera.iyer@gmail.com",
            verification_code=code,
        )
        with patch.dict(os.environ, {"HIPB_MOCK_EMAIL": "1"}):
            sent = await send_confirmation_email(
                ctx,
                trip_id="trip-ver-1",
                confirmation_token=prep["confirmation_token"],
                idempotency_key="k-email-ver-1",
                verification_code=code,
            )
        assert sent["delivery_status"] == "MOCKED_SENT"

        cancelled = await cancel_itinerary_item(
            ctx,
            trip_id="trip-ver-1",
            item_id="item-ver-1",
            idempotency_key="k-cancel-ver-1",
            expected_version=4,
            verification_code=code,
        )
        assert cancelled["item"]["status"] == "CANCELLED"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_missing_wrong_or_cross_trip_verification_rejected(tmp_path):
    """Missing, wrong, or cross-trip verification codes fail cleanly without mutating or leaking data."""
    db = await init_db(str(tmp_path / "verif_isolation.db"))
    ctx = _ctx(db)
    try:
        await create_trip(ctx, "trip-a", "Goa", 5000000, "init-a", verification_code="ALPHA-11")
        await create_trip(ctx, "trip-b", "Jaipur", 5000000, "init-b", verification_code="BETA-22")
        await create_trip(ctx, "trip-open", "Kochi", 3000000, "init-open")

        await add_travelers(
            ctx,
            "trip-a",
            [
                {
                    "traveler_id": "ta-1",
                    "name": "Alice Protected",
                    "email": "alice.prot@gmail.com",
                    "max_personal_budget_paise": 900000,
                }
            ],
            verification_code="ALPHA-11",
        )
        await hold_option(
            ctx,
            trip_id="trip-a",
            item_id="item-a1",
            category="HOTEL",
            title="Protected Resort",
            price_paise=1000000,
            cancel_fee_bps=0,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=600,
            idempotency_key="k-hold-a",
            expected_version=1,
            verification_code="ALPHA-11",
        )

        prep_a = await prepare_confirmation_email(
            ctx, "trip-a", "alice.prot@gmail.com", verification_code="ALPHA-11"
        )

        # Missing or cross-trip code rejected across all protected MCP tools
        for bad_code in (None, "", "   ", "WRONG-CODE", "BETA-22"):
            with pytest.raises(ToolError) as e_read:
                await get_itinerary_and_ledger(ctx, "trip-a", verification_code=bad_code)
            assert "Protected Resort" not in str(e_read.value)
            assert "ALPHA-11" not in str(e_read.value)

            with pytest.raises(ToolError) as e_split:
                await compute_group_split(ctx, "trip-a", verification_code=bad_code)
            assert "alice.prot@gmail.com" not in str(e_split.value)

            with pytest.raises(ToolError):
                await add_travelers(
                    ctx,
                    "trip-a",
                    [{"traveler_id": "ta-2", "name": "Bad", "email": "bad@gmail.com"}],
                    verification_code=bad_code,
                )

            with pytest.raises(ToolError):
                await hold_option(
                    ctx,
                    trip_id="trip-a",
                    item_id="item-a2",
                    category="HOTEL",
                    title="Unauthorized",
                    price_paise=500000,
                    cancel_fee_bps=0,
                    start_iso="2026-12-13T14:00:00+05:30",
                    end_iso="2026-12-14T11:00:00+05:30",
                    ttl_seconds=300,
                    idempotency_key="k-unauth-hold",
                    expected_version=2,
                    verification_code=bad_code,
                )

            with pytest.raises(ToolError):
                await commit_hold(
                    ctx,
                    trip_id="trip-a",
                    item_id="item-a1",
                    idempotency_key="k-unauth-commit",
                    expected_version=2,
                    verification_code=bad_code,
                )

            with pytest.raises(ToolError):
                await set_item_participants(
                    ctx, item_id="item-a1", traveler_ids=["ta-1"], verification_code=bad_code
                )

            with pytest.raises(ToolError):
                await set_category_budgets(ctx, "trip-a", {"HOTEL": 15000}, verification_code=bad_code)

            with pytest.raises(ToolError):
                await prepare_confirmation_email(
                    ctx, "trip-a", "alice.prot@gmail.com", verification_code=bad_code
                )

            with pytest.raises(ToolError):
                await search_top_three_options(
                    ctx,
                    trip_id="trip-a",
                    category="HOTEL",
                    destination="Goa",
                    start_iso="2026-12-10T14:00:00+05:30",
                    end_iso="2026-12-12T11:00:00+05:30",
                    verification_code=bad_code,
                )

            with pytest.raises(ToolError):
                await record_rejection_note(
                    ctx,
                    trip_id="trip-a",
                    category="HOTEL",
                    constraint_type="hard_filter",
                    field="rating",
                    operator="gte",
                    value=4.0,
                    raw_quote="4 star or better",
                    verification_code=bad_code,
                )

            with pytest.raises(ToolError):
                await send_confirmation_email(
                    ctx,
                    trip_id="trip-a",
                    confirmation_token=prep_a["confirmation_token"],
                    idempotency_key="k-unauth-email",
                    verification_code=bad_code,
                )

        # Valid passcode unlocks search_top_three_options and record_rejection_note too
        note = await record_rejection_note(
            ctx,
            trip_id="trip-a",
            category="HOTEL",
            constraint_type="hard_filter",
            field="rating",
            operator="gte",
            value=4.0,
            raw_quote="4 star or better",
            verification_code="ALPHA-11",
        )
        assert note["trip_id"] == "trip-a"
        search_ok = await search_top_three_options(
            ctx,
            trip_id="trip-a",
            category="HOTEL",
            destination="Goa",
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            verification_code="ALPHA-11",
        )
        assert len(search_ok["options"]) >= 1

        # Trip A hold remained untouched
        state_a = await get_itinerary_and_ledger(ctx, "trip-a", verification_code="ALPHA-11")
        assert state_a["items"][0]["status"] == "HELD"
        assert state_a["itinerary_version"] == 2

        # Trip A code cannot be used on Trip B or on unprotected Trip C ("trip-open")
        with pytest.raises(ToolError) as e_b:
            await get_itinerary_and_ledger(ctx, "trip-b", verification_code="ALPHA-11")
        assert "Verification failed" in str(e_b.value)

        with pytest.raises(ToolError) as e_open:
            await get_itinerary_and_ledger(ctx, "trip-open", verification_code="ALPHA-11")
        assert "Verification failed" in str(e_open.value)

        # Rotated verification code invalidates old passcode
        await set_trip_verification_code(db, "trip-open", "KOCHI-99")
        await verify_trip_code(db, "trip-open", "KOCHI-99")
        with pytest.raises(ToolError):
            await get_itinerary_and_ledger(ctx, "trip-open", verification_code=None)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_rejects_raw_government_ids_and_redacts_secrets(tmp_path):
    """Raw Aadhaar, passport, or PAN numbers are never accepted as passcodes or traveler attributes."""
    db = await init_db(str(tmp_path / "gov_id_reject.db"))
    ctx = _ctx(db)
    try:
        for gov_id in ("1234 5678 9012", "123456789012", "A1234567", "ABCDE1234F", "aadhaar-4829"):
            with pytest.raises(ToolError) as exc:
                await create_trip(
                    ctx,
                    f"trip-gov-{abs(hash(gov_id)) % 10000}",
                    "Goa",
                    3000000,
                    f"init-{abs(hash(gov_id)) % 10000}",
                    verification_code=gov_id,
                )
            assert "government ID" in str(exc.value)

        await create_trip(ctx, "trip-safe", "Goa", 3000000, "init-safe", verification_code="SAFE-77")

        # Traveler dicts containing Aadhaar/passport fields or numbers must be rejected
        with pytest.raises(ToolError):
            await add_travelers(
                ctx,
                "trip-safe",
                [
                    {
                        "traveler_id": "t1",
                        "name": "Rahul",
                        "email": "rahul@gmail.com",
                        "aadhaar": "1234 5678 9012",
                    }
                ],
                verification_code="SAFE-77",
            )

        with pytest.raises(ToolError):
            await add_travelers(
                ctx,
                "trip-safe",
                [
                    {
                        "traveler_id": "t2",
                        "name": "Rahul",
                        "email": "rahul@gmail.com",
                        "preferences": {"doc": "P1234567"},
                    }
                ],
                verification_code="SAFE-77",
            )

        # Redaction helper strips verification secrets and 12-digit IDs
        redacted = _redact_sensitive_text(
            "failed verification_code=GOA-4829 id=1234-5678-9012 at C:\\Users\\test\\hipb.db"
        )
        assert "GOA-4829" not in redacted
        assert "1234-5678-9012" not in redacted
        assert "hipb.db" not in redacted
    finally:
        await db.close()
