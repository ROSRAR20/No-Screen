"""Regression tests for cross-trip isolation, fail-closed unknown trips, verification codes, and redaction."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError

from backend.db import init_db
from backend.mcp_server import (
    AppContext,
    _redact_sensitive_text,
    add_travelers,
    cancel_itinerary_item,
    commit_hold,
    create_trip,
    get_itinerary_and_ledger,
    hold_option,
)


@pytest_asyncio.fixture
async def mcp_ctx(tmp_path: Path):
    """Provide an isolated SQLite WAL database wrapped in an MCP Context."""
    conn = await init_db(tmp_path / "yesterday_privacy.sqlite3")
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=conn)))
    try:
        yield ctx
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cross_trip_hold_cannot_be_committed_or_released_by_other_trip(mcp_ctx):
    """Verify Trip B cannot commit or cancel/release Trip A's hold."""
    await create_trip(mcp_ctx, "trip-a", "Mumbai", 8_000_000, "init-trip-a")
    await add_travelers(
        mcp_ctx,
        "trip-a",
        [
            {"traveler_id": "t-alden", "name": "Alden", "email": "alden@gmail.com"},
            {"traveler_id": "t-vachan", "name": "Vachan", "email": "vachan@gmail.com"},
            {"traveler_id": "t-dikshit", "name": "Dikshit", "email": "dikshit@gmail.com"},
        ],
    )

    await create_trip(mcp_ctx, "trip-b", "Mumbai", 5_000_000, "init-trip-b")
    await add_travelers(
        mcp_ctx,
        "trip-b",
        [{"traveler_id": "t-b1", "name": "TravelerB", "email": "travelerb@gmail.com"}],
    )

    hold_a = await hold_option(
        mcp_ctx,
        trip_id="trip-a",
        item_id="FLI:BLR:BOM:2026-12-12:AI-840",
        category="FLIGHT",
        title="Air India AI-840 (17:20)",
        price_paise=1_548_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-12T17:20:00+05:30",
        end_iso="2026-12-12T19:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-a-ai840",
        expected_version=1,
        origin="BLR",
        destination="BOM",
    )
    assert hold_a["item"]["price_paise"] == 1_548_000

    with pytest.raises(ToolError) as exc_commit:
        await commit_hold(
            mcp_ctx,
            trip_id="trip-b",
            item_id=hold_a["hold_id"],
            idempotency_key="cross-commit-b",
            expected_version=1,
        )
    assert "not found for trip trip-b" in str(exc_commit.value)

    with pytest.raises(ToolError) as exc_release:
        await cancel_itinerary_item(
            mcp_ctx,
            trip_id="trip-b",
            item_id=hold_a["hold_id"],
            idempotency_key="cross-release-b",
            expected_version=1,
        )
    assert "not found for trip trip-b" in str(exc_release.value)

    state_a = await get_itinerary_and_ledger(mcp_ctx, "trip-a")
    assert state_a["items"][0]["status"] == "HELD"
    assert state_a["ledger"]["active_holds_paise"] == 1_548_000


@pytest.mark.asyncio
async def test_unknown_trip_id_fails_closed_without_leaking_records(mcp_ctx):
    """Ensure missing, blank, or unknown trip_id never falls back to a default/latest trip."""
    await create_trip(mcp_ctx, "trip-known", "Goa", 8_000_000, "init-known")
    await add_travelers(
        mcp_ctx,
        "trip-known",
        [
            {"traveler_id": "t-1", "name": "Alden", "email": "alden@gmail.com"},
            {"traveler_id": "t-2", "name": "Vachan", "email": "vachan@gmail.com"},
            {"traveler_id": "t-3", "name": "Dikshit", "email": "dikshit@gmail.com"},
        ],
    )

    for bad_id in ("trip-nonexistent-9999", "", "   "):
        with pytest.raises(ToolError) as exc:
            await get_itinerary_and_ledger(mcp_ctx, trip_id=bad_id)
        assert "trip-known" not in str(exc.value)
        assert "alden@gmail.com" not in str(exc.value)


@pytest.mark.asyncio
async def test_traveler_verification_code_and_secret_redaction(mcp_ctx):
    """Verify trip-scoped passcode check and ensure no internal paths or secrets leak."""
    created = await create_trip(
        mcp_ctx,
        "trip-ver-yest",
        "Goa",
        8_000_000,
        "init-ver-yest",
        verification_code="ALDEN-42",
    )
    assert created["verification_required"] is True
    assert created["ledger"]["budget_paise"] == 8_000_000

    await add_travelers(
        mcp_ctx,
        "trip-ver-yest",
        [
            {
                "traveler_id": "t-alden",
                "name": "Alden",
                "email": "alden@gmail.com",
                "max_personal_budget_paise": 1_000_000,
            }
        ],
        verification_code="ALDEN-42",
    )

    with pytest.raises(ToolError) as bad_exc:
        await get_itinerary_and_ledger(mcp_ctx, trip_id="trip-ver-yest", verification_code="WRONG-CODE")
    assert "Verification failed" in str(bad_exc.value)
    assert "ALDEN-42" not in str(bad_exc.value)

    good = await get_itinerary_and_ledger(mcp_ctx, trip_id="trip-ver-yest", verification_code="ALDEN-42")
    assert good["ledger"]["budget_paise"] == 8_000_000

    serialized = f"{created} {good}"
    for forbidden in ["/home/", "/Users/", "RESEND_API_KEY", "SMTP_PASSWORD", "GROQ_API_KEY", "ALDEN-42"]:
        assert forbidden not in serialized

    redacted = _redact_sensitive_text(
        "err at /Users/alden/hipb.db GROQ_API_KEY=gsk_secret123456 verification_code=ALDEN-42"
    )
    assert "/Users/" not in redacted
    assert "gsk_secret123456" not in redacted
    assert "ALDEN-42" not in redacted
