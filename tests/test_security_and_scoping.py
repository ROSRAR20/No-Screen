"""Security, trip scoping, secret/path redaction, and safe logging regression tests."""

from __future__ import annotations

import io
import logging
import os
import sqlite3
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend import emailer
from backend.db import init_db
from backend.group import _fetch_travelers
from backend.ledger import LedgerError, submit_oob_payment
from backend.mcp_server import (
    AppContext,
    _raise_tool_error,
    add_travelers,
    apply_itinerary_change,
    cancel_itinerary_item,
    commit_hold,
    create_trip,
    get_itinerary_and_ledger,
    hold_option,
    initiate_payment,
    prepare_confirmation_email,
    preview_itinerary_change,
    record_rejection_note,
    send_confirmation_email,
    set_item_participants,
)
from voice.agent import _redact_transcript_pii


def _make_ctx(db):
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=db)))


@pytest.mark.asyncio
async def test_cross_trip_isolation_holds_itinerary_and_travelers(tmp_path):
    """Trip B cannot read, hijack, modify, cancel, or attach travelers to Trip A's records."""
    db_path = str(tmp_path / "scoping.db")
    db = await init_db(db_path)
    ctx = _make_ctx(db)
    try:
        await create_trip(ctx, "trip-a", "Goa", 5000000, "k-create-a")
        await create_trip(ctx, "trip-b", "Jaipur", 5000000, "k-create-b")

        # Add traveler to Trip A with personal budget cap & preferences
        await add_travelers(
            ctx,
            "trip-a",
            [
                {
                    "traveler_id": "trav-a1",
                    "name": "Alice Secret",
                    "email": "alice.secret@gmail.com",
                    "split_weight": 1,
                    "max_personal_budget_paise": 1500000,
                    "preferences": {"seat": "window"},
                }
            ],
        )
        await add_travelers(
            ctx,
            "trip-b",
            [
                {
                    "traveler_id": "trav-b1",
                    "name": "Bob Other",
                    "email": "bob.other@gmail.com",
                    "split_weight": 1,
                }
            ],
        )

        # Hold and commit item-a1 on Trip A
        held = await hold_option(
            ctx,
            trip_id="trip-a",
            item_id="item-a1",
            category="HOTEL",
            title="Goa Beach Villa",
            price_paise=1200000,
            cancel_fee_bps=1000,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=600,
            idempotency_key="k-hold-a1",
            expected_version=1,
        )
        assert held["itinerary_version"] == 2

        pay_a1 = await initiate_payment(ctx, "trip-a", "item-a1", idempotency_key="k-pay-a1")
        await submit_oob_payment(db, pay_a1["payment_intent_id"], pin="1234", payment_method="UPI")
        committed = await commit_hold(
            ctx,
            trip_id="trip-a",
            item_id="item-a1",
            idempotency_key="k-commit-a1",
            expected_version=2,
        )
        assert committed["item"]["status"] == "CONFIRMED"

        # 1. Trip B cannot hijack Trip A's traveler_id via add_travelers
        with pytest.raises(ToolError) as exc_hijack:
            await add_travelers(
                ctx,
                "trip-b",
                [
                    {
                        "traveler_id": "trav-a1",
                        "name": "Hijacker",
                        "email": "hijack@gmail.com",
                    }
                ],
            )
        assert "another trip" in str(exc_hijack.value)

        # Verify Trip A's traveler cap/email remained intact
        travelers_a = await _fetch_travelers(db, "trip-a")
        assert len(travelers_a) == 1
        assert travelers_a[0]["email"] == "alice.secret@gmail.com"
        assert travelers_a[0]["max_personal_budget_paise"] == 1500000

        # 2. Trip A cannot attach Trip B's traveler to item-a1
        with pytest.raises(ToolError) as exc_part:
            await set_item_participants(
                ctx,
                item_id="item-a1",
                traveler_ids=["trav-a1", "trav-b1"],
            )
        assert "do not belong to trip" in str(exc_part.value)

        # 3. Trip B cannot reuse item-a1 item_id cleanly (no raw SQLite schema leak)
        with pytest.raises(ToolError) as exc_item_reuse:
            await hold_option(
                ctx,
                trip_id="trip-b",
                item_id="item-a1",
                category="HOTEL",
                title="Other Hotel",
                price_paise=500000,
                cancel_fee_bps=0,
                start_iso="2026-12-10T14:00:00+05:30",
                end_iso="2026-12-12T11:00:00+05:30",
                ttl_seconds=600,
                idempotency_key="k-hold-b-reuse",
                expected_version=1,
            )
        assert "UNIQUE constraint" not in str(exc_item_reuse.value)
        assert "itinerary_items" not in str(exc_item_reuse.value)
        assert "another trip" in str(exc_item_reuse.value)

        # 4. Trip B cannot preview, apply change, commit, or cancel item-a1
        with pytest.raises(ToolError):
            await preview_itinerary_change(
                ctx, trip_id="trip-b", item_id="item-a1", new_price_paise=1300000
            )
        with pytest.raises(ToolError):
            await apply_itinerary_change(
                ctx,
                trip_id="trip-b",
                item_id="item-a1",
                preview_hash="deadbeef",
                idempotency_key="k-mod-b",
                expected_version=1,
                new_price_paise=1300000,
            )
        with pytest.raises(ToolError):
            await cancel_itinerary_item(
                ctx,
                trip_id="trip-b",
                item_id="item-a1",
                idempotency_key="k-cancel-b",
                expected_version=1,
            )

        # 5. Cross-trip confirmation token is rejected without naming source trip_id
        prep_a = await prepare_confirmation_email(ctx, "trip-a", "alice.secret@gmail.com")
        with pytest.raises(ToolError) as exc_tok:
            await send_confirmation_email(
                ctx,
                trip_id="trip-b",
                confirmation_token=prep_a["confirmation_token"],
                idempotency_key="k-email-b",
            )
        assert "does not belong to trip" in str(exc_tok.value)
        assert "trip-a" not in str(exc_tok.value)

        # 6. Trip B ledger never includes Trip A items or travelers
        state_b = await get_itinerary_and_ledger(ctx, "trip-b")
        travelers_b = await _fetch_travelers(db, "trip-b")
        assert state_b["items"] == []
        assert [t["traveler_id"] for t in travelers_b] == ["trav-b1"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_missing_or_empty_ids_rejected_cleanly(tmp_path):
    """Whitespace/missing trip_id or unknown trip_id fails cleanly via ToolError without SQL leaks."""
    db_path = str(tmp_path / "empty_ids.db")
    db = await init_db(db_path)
    ctx = _make_ctx(db)
    try:
        with pytest.raises(ToolError) as exc_empty:
            await create_trip(ctx, "   ", "Goa", 1000000, "k-empty")
        assert "non-empty" in str(exc_empty.value)

        with pytest.raises(ToolError) as exc_get:
            await get_itinerary_and_ledger(ctx, "")
        assert "non-empty" in str(exc_get.value)

        with pytest.raises(ToolError) as exc_note:
            await record_rejection_note(
                ctx,
                trip_id="nonexistent-trip",
                category="FLIGHT",
                constraint_type="hard_filter",
                field="departure_hour",
                operator="gte",
                value=8.0,
                raw_quote="no early flights",
            )
        assert "Trip not found" in str(exc_note.value)
        assert "FOREIGN KEY" not in str(exc_note.value)
    finally:
        await db.close()


def test_raise_tool_error_redacts_paths_secrets_and_schema():
    """MCP ToolError responses never expose DB file paths, tokens, SQLite schema, or tracebacks."""
    with pytest.raises(ToolError) as exc_unexp:
        _raise_tool_error(
            RuntimeError(
                "Crash opening C:\\Users\\rosra\\No-screen\\hipb.db with Bearer re_secret_12345678 gsk_abcdef123456"
            )
        )
    msg_unexp = str(exc_unexp.value)
    assert "Unexpected internal error" in msg_unexp
    assert "C:\\Users" not in msg_unexp
    assert "hipb.db" not in msg_unexp
    assert "re_secret_12345678" not in msg_unexp
    assert "gsk_abcdef123456" not in msg_unexp

    with pytest.raises(ToolError) as exc_db:
        _raise_tool_error(
            sqlite3.IntegrityError(
                "UNIQUE constraint failed: itinerary_items.item_id at /Users/alice/hipb.db"
            )
        )
    msg_db = str(exc_db.value)
    assert "UNIQUE constraint failed" not in msg_db
    assert "itinerary_items" not in msg_db
    assert "/Users/alice" not in msg_db

    with pytest.raises(ToolError) as exc_ledger:
        _raise_tool_error(
            LedgerError(
                "Failed against /tmp/secret.sqlite3 using AIzaSyD_example_key_12345"
            )
        )
    msg_ledger = str(exc_ledger.value)
    assert "/tmp/secret.sqlite3" not in msg_ledger
    assert "AIzaSyD_example_key_12345" not in msg_ledger
    assert "[REDACTED_PATH]" in msg_ledger
    assert "[REDACTED_SECRET]" in msg_ledger


@pytest.mark.asyncio
async def test_safe_logging_and_ephemeral_token_secret(tmp_path, caplog):
    """Mocked email logs mask recipient & omit receipt PII; API error logs redact secrets; secret is non-static."""
    # Ephemeral default token secret must not equal legacy static string when env var is unset
    if not os.getenv("HIPB_EMAIL_TOKEN_SECRET", "").strip():
        assert emailer._TOKEN_SECRET != b"hipb-email-confirm-secret-2026"

    # 1. Mocked fallback does not dump full recipient email or receipt body
    db = await init_db(str(tmp_path / "email_logs.db"))
    ctx = _make_ctx(db)
    try:
        await create_trip(ctx, "trip-log-1", "Goa", 4000000, "k-trip-log")
        await add_travelers(
            ctx,
            "trip-log-1",
            [
                {
                    "traveler_id": "t1",
                    "name": "Priya Confidential",
                    "email": "priya.confidential@gmail.com",
                    "split_weight": 1,
                }
            ],
        )
        await hold_option(
            ctx,
            trip_id="trip-log-1",
            item_id="item-log-1",
            category="HOTEL",
            title="Goa Bay Resort",
            price_paise=1000000,
            cancel_fee_bps=0,
            start_iso="2026-12-10T14:00:00+05:30",
            end_iso="2026-12-12T11:00:00+05:30",
            ttl_seconds=600,
            idempotency_key="k-hold-log",
            expected_version=1,
        )
        pay_log = await initiate_payment(ctx, "trip-log-1", "item-log-1", idempotency_key="k-pay-log")
        await submit_oob_payment(db, pay_log["payment_intent_id"], pin="1234", payment_method="UPI")
        await commit_hold(ctx, "trip-log-1", "item-log-1", "k-commit-log", 2)
        prep = await prepare_confirmation_email(ctx, "trip-log-1", "priya.confidential@gmail.com")

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="hipb.emailer"):
            with patch.dict(os.environ, {"HIPB_MOCK_EMAIL": "1"}):
                res = await send_confirmation_email(
                    ctx,
                    trip_id="trip-log-1",
                    confirmation_token=prep["confirmation_token"],
                    idempotency_key="k-send-log",
                )
        assert res["delivery_status"] == "MOCKED_SENT"
        assert "priya.confidential@gmail.com" not in caplog.text
        assert "p***@gmail.com" in caplog.text
        assert "Priya Confidential" not in caplog.text
        assert "--- TEXT RECEIPT ---" not in caplog.text
    finally:
        await db.close()

    # 2. Resend API errors redact Bearer/API tokens and local paths
    http_err = urllib.error.HTTPError(
        url="https://api.resend.com/emails",
        code=500,
        msg="Internal Server Error",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(b"Bearer re_live_secret_987654 at C:\\Users\\admin\\app.db"),
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_12345"}):
            with patch("urllib.request.urlopen", side_effect=http_err):
                err_res = await emailer._send_via_resend_https(
                    to_email="priya.confidential@gmail.com",
                    subject="Receipt",
                    html_body="<p>Hi</p>",
                )
    assert err_res["delivery_status"] == "FAILED"
    assert "re_live_secret_987654" not in err_res["error"]
    assert "re_live_secret_987654" not in caplog.text
    assert "C:\\Users\\admin" not in err_res["error"]

    # 3. Voice transcript log helper masks spoken emails & tokens
    masked_transcript = _redact_transcript_pii(
        "My email is priya.confidential@gmail.com and token re_live_secret_987654"
    )
    assert "priya.confidential@gmail.com" not in masked_transcript
    assert "p***@gmail.com" in masked_transcript
    assert "re_live_secret_987654" not in masked_transcript
