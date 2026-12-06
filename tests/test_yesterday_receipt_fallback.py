"""Regression test for in-session receipt fallback when Resend HTTPS/network fails."""

from __future__ import annotations

import pytest

from backend import emailer
from backend.db import init_db
from backend.ledger import (
    commit_hold,
    create_trip,
    hold_item,
    initiate_payment,
    submit_oob_payment,
)


@pytest.mark.asyncio
async def test_emailer_falls_back_to_in_session_receipt_on_network_error(tmp_path, monkeypatch):
    """Simulate network failure on Resend dispatch and verify RENDERED_IN_SESSION receipt + .ics output."""

    def fail_send(*args, **kwargs):
        raise OSError(101, "Network is unreachable")

    monkeypatch.setenv("RESEND_API_KEY", "re_test_12345")
    monkeypatch.setenv("HIPB_MOCK_EMAIL", "0")
    monkeypatch.setattr(emailer, "_dispatch_resend_sync", fail_send)

    db = await init_db(tmp_path / "yesterday_receipt_fallback.sqlite3")
    try:
        trip_id = "trip-mumbai-blr-dec13-d8q4"
        await create_trip(db, trip_id, "Bengaluru", 5_000_000, "init-yest-rcpt")
        await hold_item(
            db,
            trip_id=trip_id,
            item_id="FLI:BOM:BLR:2026-12-16:IX-415",
            category="FLIGHT",
            title="Air India Express IX-415 (16:00)",
            price_paise=470_400,
            cancel_fee_bps=1500,
            start_iso="2026-12-16T16:00:00+05:30",
            end_iso="2026-12-16T17:50:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-yest-rcpt",
            expected_version=1,
        )
        pay_init = await initiate_payment(
            db,
            trip_id=trip_id,
            hold_id="FLI:BOM:BLR:2026-12-16:IX-415",
            idempotency_key="pay-yest-rcpt",
        )
        await submit_oob_payment(db, pay_init["payment_intent_id"], pin="1234", payment_method="UPI")
        confirmed = await commit_hold(
            db,
            trip_id=trip_id,
            item_id="FLI:BOM:BLR:2026-12-16:IX-415",
            idempotency_key="commit-yest-rcpt",
            expected_version=2,
        )
        assert confirmed["item"]["price_paise"] == 470_400

        result = await emailer.send_confirmation_email(
            db=db,
            trip_id=trip_id,
            recipient_email="aldenrosario0240@gmail.com",
            idempotency_key="rcpt-yest-fallback-101",
        )

        assert result["delivery_status"] == "RENDERED_IN_SESSION"
        assert result["rendered_receipt"]
        assert trip_id in result["rendered_receipt"]
        assert confirmed["item"]["pnr"] in result["rendered_receipt"]
        assert "BEGIN:VCALENDAR" in result["ics_calendar"]
    finally:
        await db.close()
