"""Unit tests for Resend HTTPS (port 443) confirmation email dispatch."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from backend.emailer import _send_via_resend_https


@pytest.mark.asyncio
async def test_resend_email_success():
    """Verify Authorization header, JSON payload with base64 .ics attachment, and DELIVERED status."""
    ics_text = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    expected_b64 = base64.b64encode(ics_text.encode("utf-8")).decode("ascii")

    mock_resp = MagicMock()
    mock_resp.status = 201
    mock_resp.read.return_value = b'{"id": "re_msg_987"}'

    with patch.dict(
        os.environ,
        {
            "RESEND_API_KEY": "re_test_12345",
            "HIPB_SENDER_EMAIL": "onboarding@resend.dev",
        },
    ):
        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
            res = await _send_via_resend_https(
                to_email="alden@gmail.com",
                subject="Trip Receipt",
                html_body="<h1>Confirmed</h1>",
                ics_content=ics_text,
            )

            assert res == {
                "delivery_status": "DELIVERED",
                "message_id": "re_msg_987",
                "recipient": "alden@gmail.com",
            }
            mock_urlopen.assert_called_once()
            req = mock_urlopen.call_args.args[0]
            assert req.full_url == "https://api.resend.com/emails"
            assert req.get_method() == "POST"
            assert req.get_header("Authorization") == "Bearer re_test_12345"
            assert req.get_header("Content-type") == "application/json"
            assert req.get_header("User-agent") == "hear-it-pick-it-book-it/1.0"

            sent_payload = json.loads(req.data.decode("utf-8"))
            assert sent_payload["from"] == "Hear It, Pick It, Book It <onboarding@resend.dev>"
            assert sent_payload["to"] == ["alden@gmail.com"]
            assert sent_payload["subject"] == "Trip Receipt"
            assert sent_payload["html"] == "<h1>Confirmed</h1>"
            assert sent_payload["attachments"] == [
                {"filename": "trip_itinerary.ics", "content": expected_b64}
            ]

            # Omitting ics_content omits attachments field
            mock_urlopen.reset_mock()
            mock_resp.status = 200
            mock_resp.read.return_value = b'{"id": "re_msg_988"}'
            res_no_ics = await _send_via_resend_https(
                to_email="alden@gmail.com",
                subject="No ICS",
                html_body="<p>Hi</p>",
                ics_content=None,
            )
            assert res_no_ics["delivery_status"] == "DELIVERED"
            req2 = mock_urlopen.call_args.args[0]
            assert "attachments" not in json.loads(req2.data.decode("utf-8"))


@pytest.mark.asyncio
async def test_resend_email_missing_api_key(caplog):
    """Verify clean fallback to MOCKED_SENT without crashing when RESEND_API_KEY is empty."""
    with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
        with patch.dict(os.environ, {"RESEND_API_KEY": ""}):
            res = await _send_via_resend_https(
                to_email="alden@gmail.com",
                subject="Trip Receipt",
                html_body="<p>Receipt</p>",
            )

    assert res["delivery_status"] == "MOCKED_SENT"
    assert res["message_id"].startswith("HIPB-MOCK-")
    assert res["recipient"] == "alden@gmail.com"
    assert "[EMAIL] RESEND_API_KEY not configured. Falling back to MOCKED_SENT." in caplog.text


@pytest.mark.asyncio
async def test_resend_email_http_error(caplog):
    """Verify graceful FAILED handling when Resend returns 4xx/5xx HTTPError or URLError."""
    http_err = urllib.error.HTTPError(
        url="https://api.resend.com/emails",
        code=422,
        msg="Unprocessable Entity",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(b'{"message": "Invalid sender domain"}'),
    )

    with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_12345"}):
            with patch("urllib.request.urlopen", side_effect=http_err):
                res = await _send_via_resend_https(
                    to_email="alden@gmail.com",
                    subject="Trip Receipt",
                    html_body="<p>Receipt</p>",
                )

    assert res["delivery_status"] == "FAILED"
    assert res["recipient"] == "alden@gmail.com"
    assert "422" in res["error"]
    assert "Invalid sender domain" in res["error"]
    assert "[EMAIL] Resend API error:" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_12345"}):
            with patch(
                "urllib.request.urlopen",
                side_effect=urllib.error.URLError("DNS lookup failed"),
            ):
                res_url = await _send_via_resend_https(
                    to_email="alden@gmail.com",
                    subject="Trip Receipt",
                    html_body="<p>Receipt</p>",
                )

    assert res_url["delivery_status"] == "FAILED"
    assert "DNS lookup failed" in res_url["error"]
    assert "[EMAIL] Resend API error:" in caplog.text


@pytest.mark.asyncio
async def test_email_network_unreachable_and_sandbox_rendered_in_session(tmp_path):
    """OSError(101, Network is unreachable) and HTTP 403 sandbox errors return RENDERED_IN_SESSION."""
    from types import SimpleNamespace
    from backend.db import init_db
    from backend.ledger import commit_hold, create_trip, hold_item, initiate_payment, submit_oob_payment
    from backend.mcp_server import (
        AppContext,
        prepare_confirmation_email as mcp_prepare_confirmation_email,
        send_confirmation_email as mcp_send_confirmation_email,
    )

    ics_sample = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    # 1. Direct _send_via_resend_https under OSError(101, 'Network is unreachable')
    with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_12345"}):
        with patch(
            "urllib.request.urlopen",
            side_effect=OSError(101, "Network is unreachable"),
        ):
            direct_res = await _send_via_resend_https(
                to_email="alden@gmail.com",
                subject="Trip Receipt",
                html_body="<p>Receipt</p>",
                ics_content=ics_sample,
                rendered_text="Formatted Itinerary Receipt",
            )
    assert direct_res == {
        "delivery_status": "RENDERED_IN_SESSION",
        "recipient": "alden@gmail.com",
        "notice": "Outbound SMTP port blocked by host; full receipt delivered in-session.",
        "rendered_receipt": "Formatted Itinerary Receipt",
        "ics_calendar": ics_sample,
    }

    # 2. Direct _send_via_resend_https under HTTP 403 sandbox validation_error
    err_403 = urllib.error.HTTPError(
        url="https://api.resend.com/emails",
        code=403,
        msg="Forbidden",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(
            b'{"name":"validation_error","message":"You can only send testing emails to your own email address"}'
        ),
    )
    with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_12345"}):
        with patch("urllib.request.urlopen", side_effect=err_403):
            sbox_res = await _send_via_resend_https(
                to_email="friend@gmail.com",
                subject="Trip Receipt",
                html_body="<p>Receipt</p>",
                ics_content=ics_sample,
                rendered_text="Formatted Itinerary Receipt",
            )
    assert sbox_res["delivery_status"] == "RENDERED_IN_SESSION"
    assert sbox_res["recipient"] == "friend@gmail.com"
    assert sbox_res["rendered_receipt"] == "Formatted Itinerary Receipt"
    assert "BEGIN:VCALENDAR" in sbox_res["ics_calendar"]

    # 3. End-to-end MCP send_confirmation_email with OSError(101)
    db = await init_db(tmp_path / "emailer_fallback.sqlite3")
    try:
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
        await create_trip(db, "trip-net", "Goa", 3_000_000, "init-net")
        await hold_item(
            db,
            trip_id="trip-net",
            item_id="FLI:BLR:GOI:2026-12-13:6E-735",
            category="FLIGHT",
            title="IndiGo 6E-735 (14:40)",
            price_paise=470_400,
            cancel_fee_bps=1000,
            start_iso="2026-12-13T14:40:00+05:30",
            end_iso="2026-12-13T15:50:00+05:30",
            ttl_seconds=300,
            idempotency_key="h-net",
            expected_version=1,
        )
        pay_net = await initiate_payment(db, "trip-net", "FLI:BLR:GOI:2026-12-13:6E-735", idempotency_key="pay-net")
        await submit_oob_payment(db, pay_net["payment_intent_id"], pin="1234", payment_method="UPI")
        await commit_hold(db, "trip-net", "FLI:BLR:GOI:2026-12-13:6E-735", "c-net", expected_version=2)
        prep = await mcp_prepare_confirmation_email(ctx, "trip-net", "alden@gmail.com")
        with patch.dict(os.environ, {"BREVO_API_KEY": "", "RESEND_API_KEY": "re_test_12345", "HIPB_MOCK_EMAIL": "0"}):
            with patch(
                "urllib.request.urlopen",
                side_effect=OSError(101, "Network is unreachable"),
            ):
                receipt = await mcp_send_confirmation_email(
                    ctx,
                    trip_id="trip-net",
                    confirmation_token=prep["confirmation_token"],
                    idempotency_key="rcpt-net-101",
                )
        assert receipt["delivery_status"] == "RENDERED_IN_SESSION"
        assert receipt["recipient"] == "alden@gmail.com"
        assert receipt["notice"] == "Outbound SMTP port blocked by host; full receipt delivered in-session."
        assert receipt["rendered_receipt"]
        assert "IndiGo 6E-735" in receipt["rendered_receipt"]
        assert "BEGIN:VCALENDAR" in receipt["ics_calendar"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_commit_hold_enqueues_idempotent_receipt_outbox_and_dispatches_safely(tmp_path):
    """commit_hold atomically enqueues receipt_outbox; retries stay unique; blocked egress renders in-session."""
    from types import SimpleNamespace
    from backend.db import init_db
    from backend.emailer import (
        dispatch_outbox_item,
        dispatch_pending_outbox_for_trip,
        get_trip_receipt_outbox,
        schedule_outbox_dispatch,
    )
    from backend.ledger import (
        IdempotencyConflictError,
        LedgerError,
        commit_hold,
        create_trip,
        enqueue_receipt_outbox,
        hold_item,
        initiate_payment,
        submit_oob_payment,
    )
    from backend.mcp_server import AppContext, commit_hold as mcp_commit_hold

    db = await init_db(tmp_path / "outbox_atomic.sqlite3")
    try:
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
        await create_trip(db, "trip-out-a", "Goa", 4_000_000, "init-out-a")
        await create_trip(db, "trip-out-b", "Jaipur", 4_000_000, "init-out-b")

        await hold_item(
            db,
            trip_id="trip-out-a",
            item_id="bk-out-a1",
            category="HOTEL",
            title="Goa Lagoon Stay",
            price_paise=1_200_000,
            cancel_fee_bps=500,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-out-a1",
            expected_version=1,
        )
        pay_out_a1 = await initiate_payment(db, "trip-out-a", "bk-out-a1", idempotency_key="pay-out-a1")
        await submit_oob_payment(db, pay_out_a1["payment_intent_id"], pin="1234", payment_method="UPI")

        # 1. commit_hold atomically inserts receipt_outbox scoped to trip_id & booking_id
        committed = await mcp_commit_hold(
            ctx,
            trip_id="trip-out-a",
            item_id="bk-out-a1",
            idempotency_key="commit-out-a1",
            expected_version=2,
            recipient_email="alden@gmail.com",
        )
        assert committed["item"]["status"] == "CONFIRMED"
        assert committed["receipt_outbox"]["trip_id"] == "trip-out-a"
        assert committed["receipt_outbox"]["booking_id"] == "bk-out-a1"
        assert committed["receipt_outbox"]["status"] == "PENDING"
        assert committed["rendered_receipt"]
        assert committed["item"]["pnr"] in committed["rendered_receipt"]
        assert "BEGIN:VCALENDAR" in committed["ics_calendar"]

        # 2. Idempotent re-enqueue and commit replay do not duplicate receipt_outbox rows
        outbox_id = committed["receipt_outbox"]["outbox_id"]
        dup_enqueue = await enqueue_receipt_outbox(
            db,
            trip_id="trip-out-a",
            booking_id="bk-out-a1",
            recipient_email="alden@gmail.com",
            receipt_text=committed["rendered_receipt"],
            ics_payload=committed["ics_calendar"],
        )
        assert dup_enqueue["outbox_id"] == outbox_id
        assert dup_enqueue["idempotent_replay"] is True

        replay_commit = await commit_hold(
            db,
            trip_id="trip-out-a",
            item_id="bk-out-a1",
            idempotency_key="commit-out-a1",
            expected_version=2,
            recipient_email="alden@gmail.com",
        )
        assert replay_commit["idempotent_replay"] is True

        rows_a = await get_trip_receipt_outbox(db, "trip-out-a")
        assert len(rows_a) == 1

        # 3. Cross-trip access or re-enqueue collision is rejected cleanly
        assert await get_trip_receipt_outbox(db, "trip-out-b") == []
        with pytest.raises(LedgerError, match="not found for trip trip-out-b"):
            await dispatch_outbox_item(db, "trip-out-b", outbox_id)
        with pytest.raises(LedgerError, match="not found for trip trip-out-b"):
            await enqueue_receipt_outbox(
                db,
                trip_id="trip-out-b",
                booking_id="bk-out-a1",
                recipient_email="alden@gmail.com",
                receipt_text="spoof",
                ics_payload="spoof",
            )

        # 4. Blocked network / HTTP 403 sandbox updates status cleanly without crashing
        with patch.dict(os.environ, {"BREVO_API_KEY": "", "RESEND_API_KEY": "re_test_12345", "HIPB_MOCK_EMAIL": "0"}):
            with patch("urllib.request.urlopen", side_effect=OSError(101, "Network is unreachable")):
                dispatched = await dispatch_outbox_item(db, "trip-out-a", outbox_id)
        assert dispatched["status"] == "RENDERED_IN_SESSION"
        assert dispatched["delivery_status"] == "RENDERED_IN_SESSION"
        assert dispatched["attempts"] == 1
        assert committed["item"]["pnr"] in dispatched["rendered_receipt"]
        assert "BEGIN:VCALENDAR" in dispatched["ics_calendar"]

        # Sandbox 403 and HTTP 500 retryable FAILED handling on a second booking
        await hold_item(
            db,
            trip_id="trip-out-b",
            item_id="bk-out-b1",
            category="FLIGHT",
            title="IndiGo 6E-101",
            price_paise=450_000,
            cancel_fee_bps=0,
            start_iso="2026-12-14T08:00:00+05:30",
            end_iso="2026-12-14T09:15:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-out-b1",
            expected_version=1,
        )
        pay_out_b1 = await initiate_payment(db, "trip-out-b", "bk-out-b1", idempotency_key="pay-out-b1")
        await submit_oob_payment(db, pay_out_b1["payment_intent_id"], pin="1234", payment_method="CARD")
        committed_b = await commit_hold(
            db,
            trip_id="trip-out-b",
            item_id="bk-out-b1",
            idempotency_key="commit-out-b1",
            expected_version=2,
            recipient_email="bob@gmail.com",
        )
        outbox_b_id = committed_b["receipt_outbox"]["outbox_id"]

        # First attempt fails with HTTP 500 -> FAILED (retryable), still returns receipt & .ics
        err_500 = urllib.error.HTTPError(
            url="https://api.resend.com/emails",
            code=500,
            msg="Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"Gateway down"),
        )
        with patch.dict(os.environ, {"BREVO_API_KEY": "", "RESEND_API_KEY": "re_test_12345", "HIPB_MOCK_EMAIL": "0"}):
            with patch("urllib.request.urlopen", side_effect=err_500):
                failed_res = await dispatch_pending_outbox_for_trip(db, "trip-out-b")
        assert len(failed_res) == 1
        assert failed_res[0]["status"] == "FAILED"
        assert failed_res[0]["attempts"] == 1
        assert committed_b["item"]["pnr"] in failed_res[0]["rendered_receipt"]
        assert "BEGIN:VCALENDAR" in failed_res[0]["ics_calendar"]

        # Retry via background helper under HTTP 403 sandbox -> RENDERED_IN_SESSION
        err_403 = urllib.error.HTTPError(
            url="https://api.resend.com/emails",
            code=403,
            msg="Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"name":"validation_error","message":"sandbox"}'),
        )
        with patch.dict(os.environ, {"BREVO_API_KEY": "", "RESEND_API_KEY": "re_test_12345", "HIPB_MOCK_EMAIL": "0"}):
            with patch("urllib.request.urlopen", side_effect=err_403):
                bg_task = schedule_outbox_dispatch(db, "trip-out-b", outbox_b_id)
                assert bg_task is not None
                await bg_task

        rows_b = await get_trip_receipt_outbox(db, "trip-out-b")
        assert len(rows_b) == 1
        assert rows_b[0]["status"] == "RENDERED_IN_SESSION"
        assert rows_b[0]["attempts"] == 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_brevo_api_multi_recipient_success(tmp_path):
    """Mock Brevo POST and verify api-key header, 3 recipients, decoded .ics attachment, and SENT status."""
    from types import SimpleNamespace
    from backend.db import init_db
    from backend.emailer import get_trip_receipt_outbox
    from backend.ledger import create_trip, hold_item, initiate_payment, submit_oob_payment
    from backend.mcp_server import (
        AppContext,
        commit_hold as mcp_commit_hold,
        prepare_confirmation_email as mcp_prepare_confirmation_email,
        send_confirmation_email as mcp_send_confirmation_email,
    )

    db = await init_db(tmp_path / "brevo_ok.sqlite3")
    try:
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
        trip_id = "trip-brevo-ok"
        await create_trip(db, trip_id, "Coimbatore", 5_000_000, "init-brevo-ok")
        await hold_item(
            db,
            trip_id=trip_id,
            item_id="flt-brevo-1",
            category="FLIGHT",
            title="IndiGo 6E-745 (19:30)",
            price_paise=490_000,
            cancel_fee_bps=500,
            start_iso="2026-12-14T19:30:00+05:30",
            end_iso="2026-12-14T20:45:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-brevo-1",
            expected_version=1,
        )
        pay_brevo = await initiate_payment(db, trip_id, "flt-brevo-1", idempotency_key="pay-brevo-1")
        await submit_oob_payment(db, pay_brevo["payment_intent_id"], pin="1234", payment_method="UPI")
        committed = await mcp_commit_hold(
            ctx,
            trip_id=trip_id,
            item_id="flt-brevo-1",
            idempotency_key="commit-brevo-1",
            expected_version=2,
            recipient_email="alden@gmail.com",
        )
        pnr = committed["item"]["pnr"]

        recipients = ["alden@gmail.com", "dikshit@gmail.com", "vachan@gmail.com"]
        prep = await mcp_prepare_confirmation_email(
            ctx, trip_id=trip_id, recipient_emails=recipients
        )

        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_resp.read.return_value = b'{"messageId": "<brevo-msg-2026@smtp-relay.mailin.fr>"}'

        brevo_secret = "xkeysib-test-secret-key-999"
        with patch.dict(
            os.environ,
            {
                "BREVO_API_KEY": brevo_secret,
                "BREVO_SENDER_EMAIL": "bookings@hearitpickitbookit.app",
                "BREVO_SENDER_NAME": "Hear It, Pick It, Book It",
                "HIPB_MOCK_EMAIL": "0",
            },
        ):
            with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
                res = await mcp_send_confirmation_email(
                    ctx,
                    trip_id=trip_id,
                    confirmation_token=prep["confirmation_token"],
                    idempotency_key="rcpt-brevo-multi-1",
                )

        assert res["delivery_status"] == "SENT"
        assert res["recipients"] == recipients
        assert res["provider_message_id"] == "<brevo-msg-2026@smtp-relay.mailin.fr>"
        assert brevo_secret not in str(res)

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args.args[0]
        assert req.full_url == "https://api.brevo.com/v3/smtp/email"
        assert req.get_method() == "POST"
        assert req.get_header("Api-key") == brevo_secret
        assert req.get_header("Content-type") == "application/json"
        assert req.get_header("Accept") == "application/json"

        sent_body = json.loads(req.data.decode("utf-8"))
        assert sent_body["sender"] == {
            "name": "Hear It, Pick It, Book It",
            "email": "bookings@hearitpickitbookit.app",
        }
        assert sent_body["to"] == [
            {"email": "alden@gmail.com"},
            {"email": "dikshit@gmail.com"},
            {"email": "vachan@gmail.com"},
        ]
        assert pnr in sent_body["textContent"]
        assert sent_body["attachment"][0]["name"] == f"{trip_id}-itinerary.ics"
        decoded_ics = base64.b64decode(sent_body["attachment"][0]["content"]).decode("utf-8")
        assert "BEGIN:VCALENDAR" in decoded_ics
        assert pnr in decoded_ics

        outbox_rows = await get_trip_receipt_outbox(db, trip_id)
        assert outbox_rows[0]["status"] == "SENT"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_brevo_api_error_falls_back_to_in_session_and_redacts_key(tmp_path, caplog):
    """HTTP 401/500 or timeout from Brevo returns RENDERED_IN_SESSION with receipt/.ics and redacts BREVO_API_KEY."""
    from types import SimpleNamespace
    from backend.db import init_db
    from backend.emailer import dispatch_outbox_item, get_trip_receipt_outbox
    from backend.ledger import create_trip, hold_item, initiate_payment, submit_oob_payment
    from backend.mcp_server import (
        AppContext,
        commit_hold as mcp_commit_hold,
        send_confirmation_email as mcp_send_confirmation_email,
    )

    db = await init_db(tmp_path / "brevo_err.sqlite3")
    try:
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))
        trip_id = "trip-brevo-err"
        await create_trip(db, trip_id, "Goa", 4_000_000, "init-brevo-err")
        await hold_item(
            db,
            trip_id=trip_id,
            item_id="htl-brevo-err",
            category="HOTEL",
            title="Saffron Courtyard Goa",
            price_paise=750_000,
            cancel_fee_bps=0,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-brevo-err",
            expected_version=1,
        )
        pay_brevo_err = await initiate_payment(db, trip_id, "htl-brevo-err", idempotency_key="pay-brevo-err")
        await submit_oob_payment(db, pay_brevo_err["payment_intent_id"], pin="1234", payment_method="CARD")
        committed = await mcp_commit_hold(
            ctx,
            trip_id=trip_id,
            item_id="htl-brevo-err",
            idempotency_key="commit-brevo-err",
            expected_version=2,
            recipient_email="alden@gmail.com",
        )
        pnr = committed["item"]["pnr"]
        outbox_id = committed["receipt_outbox"]["outbox_id"]

        brevo_secret = "custom-brevo-super-secret-42"
        err_401 = urllib.error.HTTPError(
            url="https://api.brevo.com/v3/smtp/email",
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(
                f'{{"message":"unauthorized api-key {brevo_secret} from C:\\\\Users\\\\admin\\\\key.txt"}}'.encode("utf-8")
            ),
        )

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
            with patch.dict(
                os.environ,
                {
                    "BREVO_API_KEY": brevo_secret,
                    "BREVO_SENDER_EMAIL": "bookings@hearitpickitbookit.app",
                    "HIPB_MOCK_EMAIL": "0",
                },
            ):
                with patch("urllib.request.urlopen", side_effect=err_401):
                    res_401 = await mcp_send_confirmation_email(
                        ctx,
                        trip_id=trip_id,
                        recipient_emails=["alden@gmail.com", "dikshit@gmail.com"],
                        idempotency_key="rcpt-brevo-401",
                    )

        assert res_401["delivery_status"] == "RENDERED_IN_SESSION"
        assert res_401["rendered_receipt"]
        assert pnr in res_401["rendered_receipt"]
        assert "BEGIN:VCALENDAR" in res_401["ics_calendar"]
        assert res_401["intended_recipients"] == ["alden@gmail.com", "dikshit@gmail.com"]
        assert brevo_secret not in str(res_401)
        assert brevo_secret not in caplog.text
        assert "C:\\Users\\admin" not in str(res_401)

        outbox_rows = await get_trip_receipt_outbox(db, trip_id)
        assert outbox_rows[0]["status"] == "RENDERED_IN_SESSION"

        # Verify timeout also falls back cleanly via outbox dispatch without leaking secret
        await hold_item(
            db,
            trip_id=trip_id,
            item_id="act-brevo-to",
            category="ACTIVITY",
            title="Goa Heritage Walk",
            price_paise=120_000,
            cancel_fee_bps=0,
            start_iso="2026-12-11T09:00:00+05:30",
            end_iso="2026-12-11T11:00:00+05:30",
            ttl_seconds=300,
            idempotency_key="hold-brevo-to",
            expected_version=3,
        )
        pay_brevo_to = await initiate_payment(db, trip_id, "act-brevo-to", idempotency_key="pay-brevo-to")
        await submit_oob_payment(db, pay_brevo_to["payment_intent_id"], pin="1234", payment_method="UPI")
        committed_to = await mcp_commit_hold(
            ctx,
            trip_id=trip_id,
            item_id="act-brevo-to",
            idempotency_key="commit-brevo-to",
            expected_version=4,
            recipient_email="vachan@gmail.com",
        )
        outbox_to_id = committed_to["receipt_outbox"]["outbox_id"]

        with patch.dict(os.environ, {"BREVO_API_KEY": brevo_secret, "HIPB_MOCK_EMAIL": "0"}):
            with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
                res_to = await dispatch_outbox_item(db, trip_id, outbox_to_id)

        assert res_to["delivery_status"] == "RENDERED_IN_SESSION"
        assert res_to["status"] == "RENDERED_IN_SESSION"
        assert committed_to["item"]["pnr"] in res_to["rendered_receipt"]
        assert "BEGIN:VCALENDAR" in res_to["ics_calendar"]
        assert brevo_secret not in str(res_to)
    finally:
        await db.close()
