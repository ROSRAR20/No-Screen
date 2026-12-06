"""Regression tests enforcing strict per-trip isolation across ledger, group, email, and MCP tools."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.db import init_db
from backend.ledger import submit_oob_payment
from backend.mcp_server import (
    AppContext,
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
async def test_cross_trip_hold_commit_release_and_data_isolation(tmp_path):
    """Trip A holds, bookings, PNRs, caps, travelers, and emails cannot be operated on or read via Trip B."""
    db = await init_db(str(tmp_path / "trip_isolation.db"))
    ctx = _ctx(db)
    try:
        # Set up Trip A and Trip B with distinct budgets, travelers, caps, and holds
        await create_trip(ctx, "trip-alpha", "Goa", 6000000, "init-alpha")
        await create_trip(ctx, "trip-beta", "Jaipur", 4500000, "init-beta")

        await add_travelers(
            ctx,
            "trip-alpha",
            [
                {
                    "traveler_id": "trav-alpha-1",
                    "name": "Asha Rao",
                    "email": "asha.rao@gmail.com",
                    "split_weight": 2,
                    "max_personal_budget_paise": 2000000,
                }
            ],
        )
        await add_travelers(
            ctx,
            "trip-beta",
            [
                {
                    "traveler_id": "trav-beta-1",
                    "name": "Vikram Nair",
                    "email": "vikram.nair@gmail.com",
                    "split_weight": 1,
                    "max_personal_budget_paise": 1000000,
                }
            ],
        )

        # Trip A places a hold
        hold_a = await hold_option(
            ctx,
            trip_id="trip-alpha",
            item_id="hold-alpha-1",
            category="HOTEL",
            title="Alpha Cliff Resort",
            price_paise=1800000,
            cancel_fee_bps=1000,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-13T11:00:00+05:30",
            ttl_seconds=600,
            idempotency_key="k-hold-alpha-1",
            expected_version=1,
        )
        hold_a_id = hold_a["hold_id"]
        assert hold_a_id == "hold-alpha-1"

        # Trip B places its own distinct hold
        hold_b = await hold_option(
            ctx,
            trip_id="trip-beta",
            item_id="hold-beta-1",
            category="HOTEL",
            title="Beta Heritage Haveli",
            price_paise=900000,
            cancel_fee_bps=500,
            start_iso="2026-12-15T14:00:00+05:30",
            end_iso="2026-12-17T11:00:00+05:30",
            ttl_seconds=600,
            idempotency_key="k-hold-beta-1",
            expected_version=1,
        )
        assert hold_b["hold_id"] == "hold-beta-1"

        # 1. Trip A's hold_id CANNOT be committed under Trip B
        with pytest.raises(ToolError) as exc_commit:
            await commit_hold(
                ctx,
                trip_id="trip-beta",
                item_id=hold_a_id,
                idempotency_key="k-cross-commit",
                expected_version=hold_b["itinerary_version"],
            )
        msg_commit = str(exc_commit.value)
        assert "not found for trip trip-beta" in msg_commit
        assert "trip-alpha" not in msg_commit
        assert "Alpha Cliff Resort" not in msg_commit

        # Trip A's hold must remain HELD with unchanged version
        state_a_before = await get_itinerary_and_ledger(ctx, "trip-alpha")
        assert state_a_before["itinerary_version"] == 2
        assert state_a_before["items"][0]["status"] == "HELD"

        # 2. Trip A's hold_id CANNOT be released/cancelled under Trip B while HELD
        with pytest.raises(ToolError) as exc_cancel_held:
            await cancel_itinerary_item(
                ctx,
                trip_id="trip-beta",
                item_id=hold_a_id,
                idempotency_key="k-cross-cancel-held",
                expected_version=hold_b["itinerary_version"],
            )
        assert "not found for trip trip-beta" in str(exc_cancel_held.value)
        assert "trip-alpha" not in str(exc_cancel_held.value)

        # Confirm both holds on their respective owning trips via OOB payment
        pay_a = await initiate_payment(ctx, "trip-alpha", hold_a_id, idempotency_key="k-pay-alpha-1")
        await submit_oob_payment(db, pay_a["payment_intent_id"], pin="1234", payment_method="UPI")
        conf_a = await commit_hold(
            ctx,
            trip_id="trip-alpha",
            item_id=hold_a_id,
            idempotency_key="k-commit-alpha-1",
            expected_version=2,
        )
        pay_b = await initiate_payment(ctx, "trip-beta", "hold-beta-1", idempotency_key="k-pay-beta-1")
        await submit_oob_payment(db, pay_b["payment_intent_id"], pin="1234", payment_method="UPI")
        conf_b = await commit_hold(
            ctx,
            trip_id="trip-beta",
            item_id="hold-beta-1",
            idempotency_key="k-commit-beta-1",
            expected_version=2,
        )
        pnr_a = conf_a["item"]["pnr"]
        pnr_b = conf_b["item"]["pnr"]
        assert pnr_a and pnr_b and pnr_a != pnr_b

        # 3. Confirmed item on Trip A CANNOT be cancelled/released, previewed, or modified under Trip B
        with pytest.raises(ToolError) as exc_cancel_conf:
            await cancel_itinerary_item(
                ctx,
                trip_id="trip-beta",
                item_id=hold_a_id,
                idempotency_key="k-cross-cancel-conf",
                expected_version=3,
            )
        assert "not found for trip trip-beta" in str(exc_cancel_conf.value)
        assert pnr_a not in str(exc_cancel_conf.value)

        with pytest.raises(ToolError) as exc_preview:
            await preview_itinerary_change(
                ctx,
                trip_id="trip-beta",
                item_id=hold_a_id,
                new_price_paise=1900000,
            )
        assert "not found for trip trip-beta" in str(exc_preview.value)

        with pytest.raises(ToolError) as exc_apply:
            await apply_itinerary_change(
                ctx,
                trip_id="trip-beta",
                item_id=hold_a_id,
                preview_hash="deadbeef",
                idempotency_key="k-cross-apply",
                expected_version=3,
                new_price_paise=1900000,
            )
        assert "not found for trip trip-beta" in str(exc_apply.value)

        # 4. Cross-trip traveler cap/split/PII isolation
        split_a = await compute_group_split(ctx, "trip-alpha")
        split_b = await compute_group_split(ctx, "trip-beta")
        assert [t["traveler_id"] for t in split_a["travelers"]] == ["trav-alpha-1"]
        assert split_a["travelers"][0]["email"] == "asha.rao@gmail.com"
        assert split_a["travelers"][0]["max_personal_budget_paise"] == 2000000
        assert [t["traveler_id"] for t in split_b["travelers"]] == ["trav-beta-1"]
        assert split_b["travelers"][0]["email"] == "vikram.nair@gmail.com"
        assert split_b["travelers"][0]["max_personal_budget_paise"] == 1000000

        # Trip B cannot steal Trip A's traveler_id or attach Trip B's traveler to Trip A's item
        with pytest.raises(ToolError):
            await add_travelers(
                ctx,
                "trip-beta",
                [{"traveler_id": "trav-alpha-1", "name": "Spoof", "email": "spoof@gmail.com"}],
            )
        with pytest.raises(ToolError):
            await set_item_participants(ctx, item_id=hold_a_id, traveler_ids=["trav-beta-1"])
        with pytest.raises(ToolError) as exc_part_scope:
            await set_item_participants(
                ctx,
                item_id=hold_a_id,
                traveler_ids=["trav-alpha-1"],
                trip_id="trip-beta",
            )
        assert "not found for trip trip-beta" in str(exc_part_scope.value)
        assert "trip-alpha" not in str(exc_part_scope.value)

        # 5. Cross-trip confirmation token and email receipt scoping
        prep_a = await prepare_confirmation_email(ctx, "trip-alpha", "asha.rao@gmail.com")
        with pytest.raises(ToolError) as exc_email_tok:
            await send_confirmation_email(
                ctx,
                trip_id="trip-beta",
                confirmation_token=prep_a["confirmation_token"],
                idempotency_key="k-cross-email",
            )
        assert "does not belong to trip" in str(exc_email_tok.value)
        assert "trip-alpha" not in str(exc_email_tok.value)

        prep_b = await prepare_confirmation_email(ctx, "trip-beta", "vikram.nair@gmail.com")
        with patch.dict(os.environ, {"HIPB_MOCK_EMAIL": "1"}):
            sent_b = await send_confirmation_email(
                ctx,
                trip_id="trip-beta",
                confirmation_token=prep_b["confirmation_token"],
                idempotency_key="k-send-beta",
            )
        assert sent_b["trip_id"] == "trip-beta"
        assert pnr_b in sent_b["text_body"]
        assert pnr_a not in sent_b["text_body"]
        assert "asha.rao@gmail.com" not in sent_b["text_body"]
        assert "Alpha Cliff Resort" not in sent_b["text_body"]

        # Trip A cannot reuse Trip B's confirmation email idempotency_key
        with pytest.raises(ToolError) as exc_email_idem:
            await send_confirmation_email(
                ctx,
                trip_id="trip-alpha",
                confirmation_token=prep_a["confirmation_token"],
                idempotency_key="k-send-beta",
            )
        assert "Idempotency conflict" in str(exc_email_idem.value)

        # 6. Verify Trip A and Trip B states remained completely independent
        final_a = await get_itinerary_and_ledger(ctx, "trip-alpha")
        final_b = await get_itinerary_and_ledger(ctx, "trip-beta")
        assert [it["item_id"] for it in final_a["items"]] == ["hold-alpha-1"]
        assert final_a["items"][0]["status"] == "CONFIRMED"
        assert [it["item_id"] for it in final_b["items"]] == ["hold-beta-1"]
        assert final_b["items"][0]["status"] == "CONFIRMED"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_nonexistent_and_blank_trip_id_never_falls_back(tmp_path):
    """Reading or mutating missing/non-existent trip_ids fails cleanly without exposing Trip A data."""
    db = await init_db(str(tmp_path / "missing_trip.db"))
    ctx = _ctx(db)
    try:
        # Seed an existing trip so any fallback to "most recent" or "default" trip would leak it
        await create_trip(ctx, "trip-existing", "Goa", 5000000, "init-existing")
        await add_travelers(
            ctx,
            "trip-existing",
            [
                {
                    "traveler_id": "trav-ex-1",
                    "name": "Existing User",
                    "email": "existing.user@gmail.com",
                    "max_personal_budget_paise": 1200000,
                }
            ],
        )
        await hold_option(
            ctx,
            trip_id="trip-existing",
            item_id="hold-existing-1",
            category="HOTEL",
            title="Existing Secret Resort",
            price_paise=1000000,
            cancel_fee_bps=0,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=600,
            idempotency_key="k-hold-ex",
            expected_version=1,
        )

        for bad_trip_id in ("trip-does-not-exist", "", "   "):
            with pytest.raises(ToolError) as e1:
                await get_itinerary_and_ledger(ctx, bad_trip_id)
            assert "Existing Secret Resort" not in str(e1.value)
            assert "trip-existing" not in str(e1.value)

            with pytest.raises(ToolError):
                await search_top_three_options(
                    ctx,
                    trip_id=bad_trip_id,
                    category="HOTEL",
                    destination="Goa",
                    start_iso="2026-12-10T14:00:00+05:30",
                    end_iso="2026-12-12T11:00:00+05:30",
                )

            with pytest.raises(ToolError) as e_hold:
                await hold_option(
                    ctx,
                    trip_id=bad_trip_id,
                    item_id="hold-existing-1",
                    category="FLIGHT",
                    title="Attempted Cross Hold",
                    price_paise=500000,
                    cancel_fee_bps=0,
                    start_iso="2026-12-10T09:00:00+05:30",
                    end_iso="2026-12-10T11:00:00+05:30",
                    ttl_seconds=300,
                    idempotency_key="k-hold-ex",
                    expected_version=1,
                    origin="BLR",
                    destination="GOI",
                )
            # Must reject missing trip BEFORE checking global idempotency or item table
            assert "Existing Secret Resort" not in str(e_hold.value)
            assert "Idempotency key reused" not in str(e_hold.value)

            with pytest.raises(ToolError) as e_commit:
                await commit_hold(
                    ctx,
                    trip_id=bad_trip_id,
                    item_id="hold-existing-1",
                    idempotency_key="k-bad-commit",
                    expected_version=1,
                )
            assert "Existing Secret Resort" not in str(e_commit.value)

            with pytest.raises(ToolError) as e_cancel:
                await cancel_itinerary_item(
                    ctx,
                    trip_id=bad_trip_id,
                    item_id="hold-existing-1",
                    idempotency_key="k-bad-cancel",
                    expected_version=1,
                )
            assert "Existing Secret Resort" not in str(e_cancel.value)

            with pytest.raises(ToolError):
                await compute_group_split(ctx, bad_trip_id)

            with pytest.raises(ToolError):
                await set_category_budgets(ctx, bad_trip_id, {"HOTEL": 10000})

            with pytest.raises(ToolError):
                await prepare_confirmation_email(ctx, bad_trip_id, "someone@gmail.com")

            with pytest.raises(ToolError):
                await record_rejection_note(
                    ctx,
                    trip_id=bad_trip_id,
                    category="HOTEL",
                    constraint_type="hard_filter",
                    field="rating",
                    operator="gte",
                    value=4.0,
                    raw_quote="4 star or better",
                )

            with pytest.raises(ToolError):
                await add_travelers(
                    ctx,
                    bad_trip_id,
                    [{"traveler_id": "trav-new", "name": "New", "email": "new@gmail.com"}],
                )
    finally:
        await db.close()
