"""Automated tests for integer-paise simulated payment gateway and commit_hold payment gate."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from backend.db import init_db
from backend.mcp_server import (
    AppContext,
    add_travelers,
    check_payment_status,
    commit_hold,
    create_http_app,
    create_trip,
    get_itinerary_and_ledger,
    hold_option,
    initiate_payment,
    mcp,
)


@pytest_asyncio.fixture
async def mcp_ctx(tmp_path: Path, monkeypatch):
    """Provide an isolated SQLite WAL database wrapped in an MCP Context."""
    db_file = tmp_path / "payment_gateway.sqlite3"
    monkeypatch.setenv("HIPB_DB_PATH", str(db_file))
    conn = await init_db(db_file)
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext(db=conn)))
    try:
        yield ctx, conn
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_successful_payment_enables_commit_hold(mcp_ctx):
    """Verify hold_option -> initiate_payment -> OOB POST submit(1234) -> commit_hold succeeds and generates a PNR."""
    from starlette.testclient import TestClient

    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-pay-ok", "Goa", 5_000_000, "init-pay-ok")

    hold = await hold_option(
        ctx,
        trip_id="trip-pay-ok",
        item_id="hold-pay-1",
        category="HOTEL",
        title="Goa Bay Resort",
        price_paise=1_200_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-pay-1-key",
        expected_version=1,
    )
    assert hold["item"]["status"] == "HELD"

    payment = await initiate_payment(
        ctx,
        trip_id="trip-pay-ok",
        hold_id=hold["hold_id"],
        idempotency_key="pay-ok-key-1",
    )
    assert payment["success"] is True
    assert payment["status"] == "AWAITING_PAYMENT"
    assert payment["payment_id"].startswith("PAY-")
    assert type(payment["amount_paise"]) is int
    assert payment["amount_paise"] == 1_200_000

    client = TestClient(create_http_app())
    resp = client.post(
        f"/pay/{payment['payment_intent_id']}/submit",
        data={"payment_method": "UPI", "pin": "1234"},
    )
    assert resp.status_code == 200

    committed = await commit_hold(
        ctx,
        trip_id="trip-pay-ok",
        item_id=hold["hold_id"],
        idempotency_key="commit-pay-ok-1",
        expected_version=2,
    )
    assert committed["item"]["status"] == "CONFIRMED"
    assert committed["item"]["pnr"].startswith("HIPB-HOT-")
    assert committed["ledger"]["net_committed_paise"] == 1_200_000
    assert committed["ledger"]["active_holds_paise"] == 0

    async with db.execute(
        "SELECT status, amount_paise, payment_method FROM payments WHERE trip_id = ? AND hold_id = ?",
        ("trip-pay-ok", "hold-pay-1"),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    assert row["status"] == "SUCCEEDED"
    assert row["amount_paise"] == 1_200_000
    assert row["payment_method"] == "UPI"


@pytest.mark.asyncio
async def test_commit_hold_fails_without_prior_payment(mcp_ctx):
    """Verify commit_hold rejects missing OR AWAITING_PAYMENT holds with exact PAYMENT_NOT_AUTHORIZED error."""
    ctx, _ = mcp_ctx
    await create_trip(ctx, "trip-no-pay", "Goa", 4_000_000, "init-no-pay")

    hold = await hold_option(
        ctx,
        trip_id="trip-no-pay",
        item_id="hold-no-pay",
        category="HOTEL",
        title="Unpaid Villa",
        price_paise=900_000,
        cancel_fee_bps=500,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-no-pay-key",
        expected_version=1,
    )

    expected_err = {
        "success": False,
        "error": "PAYMENT_NOT_AUTHORIZED",
        "message": "User must complete payment via the payment_url / QR code first.",
    }
    res = await commit_hold(
        ctx,
        trip_id="trip-no-pay",
        item_id=hold["hold_id"],
        idempotency_key="commit-no-pay",
        expected_version=2,
    )
    assert res == expected_err

    # Also rejected while payment exists in AWAITING_PAYMENT
    intent = await initiate_payment(ctx, trip_id="trip-no-pay", hold_id=hold["hold_id"])
    assert intent["status"] == "AWAITING_PAYMENT"
    res_awaiting = await commit_hold(
        ctx,
        trip_id="trip-no-pay",
        item_id=hold["hold_id"],
        idempotency_key="commit-awaiting-pay",
        expected_version=2,
    )
    assert res_awaiting == expected_err

    state = await get_itinerary_and_ledger(ctx, "trip-no-pay")
    assert state["items"][0]["status"] == "HELD"
    assert state["items"][0]["pnr"] is None
    assert state["itinerary_version"] == 2
    assert state["ledger"]["active_holds_paise"] == 900_000
    assert state["ledger"]["net_committed_paise"] == 0


@pytest.mark.asyncio
async def test_declined_payment_leaves_hold_uncommitted(mcp_ctx):
    """Verify OOB declined PIN (and TRIP_NOT_FOUND) leave the hold intact."""
    from starlette.testclient import TestClient

    ctx, _ = mcp_ctx

    missing_trip = await initiate_payment(
        ctx,
        trip_id="trip-does-not-exist",
        hold_id="hold-x",
    )
    assert missing_trip["success"] is False
    assert missing_trip["error"] == "TRIP_NOT_FOUND"

    await create_trip(ctx, "trip-declined", "Jaipur", 3_000_000, "init-declined")
    hold = await hold_option(
        ctx,
        trip_id="trip-declined",
        item_id="hold-declined-1",
        category="HOTEL",
        title="Jaipur Palace Stay",
        price_paise=800_000,
        cancel_fee_bps=1000,
        start_iso="2026-12-14T14:00:00+05:30",
        end_iso="2026-12-16T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-declined-key",
        expected_version=1,
    )

    intent = await initiate_payment(
        ctx,
        trip_id="trip-declined",
        hold_id=hold["hold_id"],
        idempotency_key="pay-declined-1",
    )
    assert intent["status"] == "AWAITING_PAYMENT"

    client = TestClient(create_http_app())
    client.post(
        f"/pay/{intent['payment_intent_id']}/submit",
        data={"payment_method": "CARD", "pin": "0000"},
    )
    checked = await check_payment_status(ctx, "trip-declined", intent["payment_intent_id"])
    assert checked["status"] == "DECLINED"
    assert checked["amount_paise"] == 800_000

    # commit_hold still returns PAYMENT_NOT_AUTHORIZED because payment was declined
    blocked = await commit_hold(
        ctx,
        trip_id="trip-declined",
        item_id=hold["hold_id"],
        idempotency_key="commit-after-decline",
        expected_version=2,
    )
    assert blocked == {
        "success": False,
        "error": "PAYMENT_NOT_AUTHORIZED",
        "message": "User must complete payment via the payment_url / QR code first.",
    }

    state = await get_itinerary_and_ledger(ctx, "trip-declined")
    assert state["items"][0]["status"] == "HELD"
    assert state["ledger"]["active_holds_paise"] == 800_000
    assert state["ledger"]["net_committed_paise"] == 0


@pytest.mark.asyncio
async def test_payment_idempotency_key(mcp_ctx):
    """Verify calling initiate_payment twice with identical idempotency_key returns cached record with no duplicate rows."""
    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-idem-pay", "Kochi", 4_000_000, "init-idem-pay")
    await hold_option(
        ctx,
        trip_id="trip-idem-pay",
        item_id="hold-idem-1",
        category="HOTEL",
        title="Fort Kochi Inn",
        price_paise=600_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-idem-key",
        expected_version=1,
    )

    first = await initiate_payment(
        ctx,
        trip_id="trip-idem-pay",
        hold_id="hold-idem-1",
        idempotency_key="pay-idem-unique-1",
    )
    second = await initiate_payment(
        ctx,
        trip_id="trip-idem-pay",
        hold_id="hold-idem-1",
        idempotency_key="pay-idem-unique-1",
    )
    assert first["success"] is True
    assert second["idempotent_replay"] is True
    assert second["payment_intent_id"] == first["payment_intent_id"]
    assert second["status"] == "AWAITING_PAYMENT"
    assert second["amount_paise"] == first["amount_paise"] == 600_000

    async with db.execute(
        "SELECT COUNT(*) FROM payments WHERE idempotency_key = ?",
        ("pay-idem-unique-1",),
    ) as cur:
        assert (await cur.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_cross_trip_payment_rejected(mcp_ctx):
    """Verify Trip B cannot initiate payment for a hold belonging to Trip A."""
    ctx, db = mcp_ctx
    await create_trip(ctx, "trip-pay-a", "Goa", 5_000_000, "init-pay-a")
    await create_trip(ctx, "trip-pay-b", "Jaipur", 5_000_000, "init-pay-b")

    hold_a = await hold_option(
        ctx,
        trip_id="trip-pay-a",
        item_id="hold-a-only",
        category="HOTEL",
        title="Trip A Resort",
        price_paise=1_000_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-a-key",
        expected_version=1,
    )

    cross = await initiate_payment(
        ctx,
        trip_id="trip-pay-b",
        hold_id=hold_a["hold_id"],
        idempotency_key="pay-cross-b",
    )
    assert cross["success"] is False
    assert cross["error"] == "HOLD_NOT_FOUND"
    assert "trip-pay-a" not in cross["message"]
    assert "Trip A Resort" not in cross["message"]

    async with db.execute(
        "SELECT COUNT(*) FROM payments WHERE trip_id = 'trip-pay-b'"
    ) as cur:
        assert (await cur.fetchone())[0] == 0

    # Personal cap violation check: traveler cap 500,000 < held item 800,000
    await create_trip(ctx, "trip-cap-pay", "Goa", 4_000_000, "init-cap-pay")
    await add_travelers(
        ctx,
        "trip-cap-pay",
        [
            {
                "traveler_id": "t-cap-1",
                "name": "Capped Traveler",
                "email": "capped@gmail.com",
                "max_personal_budget_paise": 500_000,
            }
        ],
    )
    await hold_option(
        ctx,
        trip_id="trip-cap-pay",
        item_id="hold-over-cap",
        category="HOTEL",
        title="Over Cap Resort",
        price_paise=800_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-over-cap-key",
        expected_version=1,
    )
    cap_res = await initiate_payment(
        ctx,
        trip_id="trip-cap-pay",
        hold_id="hold-over-cap",
    )
    assert cap_res["success"] is False
    assert cap_res["error"] == "PERSONAL_CAP_EXCEEDED"


@pytest.mark.asyncio
async def test_oob_payment_full_flow_decline_then_approve(mcp_ctx, monkeypatch):
    """Verify initiate_payment -> OOB checkout (0000 decline, 1234 success) -> check_payment_status -> commit_hold."""
    from starlette.testclient import TestClient

    monkeypatch.setenv("PUBLIC_BASE_URL", "https://hipb-test.example.com/")
    ctx, db = mcp_ctx

    await create_trip(ctx, "trip-oob-1", "Goa", 5_000_000, "init-oob-1")
    hold = await hold_option(
        ctx,
        trip_id="trip-oob-1",
        item_id="hold-oob-hotel",
        category="HOTEL",
        title="Aloha Retreat Goa",
        price_paise=1_200_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-oob-key",
        expected_version=1,
    )

    intent = await initiate_payment(
        ctx,
        trip_id="trip-oob-1",
        hold_id=hold["hold_id"],
        idempotency_key="oob-intent-1",
    )
    assert intent["success"] is True
    assert intent["status"] == "AWAITING_PAYMENT"
    assert isinstance(intent["amount_paise"], int)
    assert intent["amount_paise"] == 1_200_000
    assert intent["amount_rupees"] == "₹12,000"
    pid = intent["payment_intent_id"]
    assert intent["payment_url"] == f"https://hipb-test.example.com/pay/{pid}"
    assert isinstance(intent["qr_code_text"], str) and len(intent["qr_code_text"]) > 20
    assert any(ch in intent["qr_code_text"] for ch in ("█", "▀", "▄"))
    assert "api.qrserver.com/v1/create-qr-code" in intent["qr_code_url"]
    assert "qr_code_text verbatim" in intent["assistant_instruction"]
    assert "check_payment_status" in intent["assistant_instruction"]

    # Idempotency replay returns same intent with no duplicate rows
    replay = await initiate_payment(
        ctx,
        trip_id="trip-oob-1",
        hold_id=hold["hold_id"],
        idempotency_key="oob-intent-1",
    )
    assert replay["idempotent_replay"] is True
    assert replay["payment_intent_id"] == pid

    # commit_hold is blocked before user pays out-of-band
    blocked_before = await commit_hold(
        ctx,
        trip_id="trip-oob-1",
        item_id=hold["hold_id"],
        idempotency_key="commit-oob-before",
        expected_version=2,
    )
    assert blocked_before["success"] is False
    assert blocked_before["error"] == "PAYMENT_NOT_AUTHORIZED"

    status_wait = await check_payment_status(ctx, "trip-oob-1", pid)
    assert status_wait["success"] is True
    assert status_wait["status"] == "AWAITING_PAYMENT"
    assert status_wait["amount_paise"] == 1_200_000

    client = TestClient(create_http_app())

    # 1) GET checkout page renders merchant, amount, PIN input, and demo hint
    get_resp = client.get(f"/pay/{pid}")
    assert get_resp.status_code == 200
    assert "Hear It, Pick It, Book It" in get_resp.text
    assert "₹12,000" in get_resp.text
    assert 'type="password"' in get_resp.text
    assert f'/pay/{pid}/submit' in get_resp.text
    assert "Demo PIN: 1234 = Success, 0000 = Decline" in get_resp.text

    # 2) POST decline PIN 0000 -> DECLINED, commit_hold still rejected
    decline_resp = client.post(
        f"/pay/{pid}/submit",
        data={"payment_method": "CARD", "pin": "0000"},
    )
    assert decline_resp.status_code == 200
    assert "Payment Declined — please try again" in decline_resp.text
    assert "0000" not in decline_resp.text

    status_declined = await check_payment_status(ctx, "trip-oob-1", pid)
    assert status_declined["status"] == "DECLINED"
    assert status_declined["payment_method"] == "CARD"

    blocked_declined = await commit_hold(
        ctx,
        trip_id="trip-oob-1",
        item_id=hold["hold_id"],
        idempotency_key="commit-oob-declined",
        expected_version=2,
    )
    assert blocked_declined["success"] is False
    assert blocked_declined["error"] == "PAYMENT_NOT_AUTHORIZED"

    # 3) POST success PIN 1234 -> SUCCEEDED, PIN never persisted or returned, commit_hold succeeds
    ok_resp = client.post(
        f"/pay/{pid}/submit",
        data={"payment_method": "UPI", "pin": "1234"},
    )
    assert ok_resp.status_code == 200
    assert "Payment Confirmed — return to your assistant to finalize booking" in ok_resp.text
    assert "1234" not in ok_resp.text

    status_ok = await check_payment_status(ctx, "trip-oob-1", pid)
    assert status_ok["success"] is True
    assert status_ok["status"] == "SUCCEEDED"
    assert status_ok["payment_method"] == "UPI"
    assert status_ok["amount_paise"] == 1_200_000
    assert "1234" not in str(status_ok)

    async with db.execute(
        "SELECT * FROM payments WHERE payment_id = ?",
        (pid,),
    ) as cur:
        row = dict(await cur.fetchone())
    assert row["status"] == "SUCCEEDED"
    assert row["payment_method"] == "UPI"
    assert "pin" not in row
    assert "1234" not in str(row)

    committed = await commit_hold(
        ctx,
        trip_id="trip-oob-1",
        item_id=hold["hold_id"],
        idempotency_key="commit-oob-ok",
        expected_version=2,
    )
    assert committed["item"]["status"] == "CONFIRMED"
    assert committed["item"]["pnr"].startswith("HIPB-HOT-")


@pytest.mark.asyncio
async def test_oob_payment_isolation_404_and_no_pin_in_mcp_schema(mcp_ctx):
    """Verify cross-trip isolation, 404 HTML for unknown intents, and zero PIN inputs in MCP tool schemas."""
    from starlette.testclient import TestClient

    ctx, _ = mcp_ctx
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert "simulate_payment" not in tool_names
    assert "initiate_payment" in tool_names
    assert "check_payment_status" in tool_names
    by_name = {t.name: t for t in tools}
    assert by_name["check_payment_status"].annotations.read_only_hint is True
    for tool in tools:
        props = (tool.input_schema or {}).get("properties") or {}
        for param_name in props:
            assert "pin" not in param_name.lower(), f"MCP tool {tool.name} must not accept PIN param {param_name}"

    await create_trip(ctx, "trip-oob-a", "Goa", 4_000_000, "init-oob-a")
    await create_trip(ctx, "trip-oob-b", "Jaipur", 4_000_000, "init-oob-b")
    hold_a = await hold_option(
        ctx,
        trip_id="trip-oob-a",
        item_id="hold-oob-a",
        category="HOTEL",
        title="Trip A Secret Stay",
        price_paise=750_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-oob-a-key",
        expected_version=1,
    )
    intent_a = await initiate_payment(ctx, trip_id="trip-oob-a", hold_id=hold_a["hold_id"])
    pid_a = intent_a["payment_intent_id"]

    # Trip B cannot initiate payment for Trip A hold or inspect Trip A payment_intent_id
    cross_init = await initiate_payment(ctx, trip_id="trip-oob-b", hold_id=hold_a["hold_id"])
    assert cross_init["success"] is False
    assert cross_init["error"] == "HOLD_NOT_FOUND"
    assert "trip-oob-a" not in cross_init["message"]

    cross_check = await check_payment_status(ctx, trip_id="trip-oob-b", payment_intent_id=pid_a)
    assert cross_check["success"] is False
    assert cross_check["error"] == "PAYMENT_NOT_FOUND"

    # Unknown payment_intent_id returns 404 HTML
    client = TestClient(create_http_app())
    missing_get = client.get("/pay/PAY-DOESNOTEXIST")
    assert missing_get.status_code == 404
    missing_post = client.post("/pay/PAY-DOESNOTEXIST/submit", data={"pin": "1234"})
    assert missing_post.status_code == 404


@pytest.mark.asyncio
async def test_initiate_payment_generates_unicode_qr_and_clean_url(mcp_ctx, monkeypatch):
    """Verify initiate_payment strips trailing slashes from PUBLIC_BASE_URL and returns a Unicode half-block QR."""
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://no-screen-mcp.onrender.com///")
    ctx, _ = mcp_ctx
    await create_trip(ctx, "trip-qr-1", "Goa", 3_000_000, "init-qr-1")
    hold = await hold_option(
        ctx,
        trip_id="trip-qr-1",
        item_id="hold-qr-1",
        category="HOTEL",
        title="Coastal Palms Goa",
        price_paise=800_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-qr-key",
        expected_version=1,
    )

    res = await initiate_payment(
        ctx,
        trip_id="trip-qr-1",
        hold_id=hold["hold_id"],
        idempotency_key="pay-qr-key",
    )
    assert res["success"] is True
    url = res["payment_url"]
    assert url == f"https://no-screen-mcp.onrender.com/pay/{res['payment_intent_id']}"
    assert "//" not in url.split("://", 1)[1]

    qr_text = res["qr_code_text"]
    assert isinstance(qr_text, str) and qr_text.strip() != ""
    assert any(block in qr_text for block in ("█", "▀", "▄"))
    assert "```" in res["assistant_instruction"]


@pytest.mark.asyncio
async def test_security_freeze_zero_pin_storage_no_list_trips_and_cross_trip_isolation(mcp_ctx):
    """Verify no list_trips tool, cross-trip check/commit fails closed, and submitted PIN is never persisted in SQLite."""
    from starlette.testclient import TestClient

    ctx, db = mcp_ctx
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert "list_trips" not in tool_names

    await create_trip(ctx, "trip-freeze-a", "Goa", 4_000_000, "init-freeze-a")
    await create_trip(ctx, "trip-freeze-b", "Coorg", 4_000_000, "init-freeze-b")
    hold_a = await hold_option(
        ctx,
        trip_id="trip-freeze-a",
        item_id="hold-freeze-a",
        category="HOTEL",
        title="Freeze Villa A",
        price_paise=950_000,
        cancel_fee_bps=0,
        start_iso="2026-12-10T14:00:00+05:30",
        end_iso="2026-12-12T11:00:00+05:30",
        ttl_seconds=300,
        idempotency_key="hold-freeze-a-key",
        expected_version=1,
    )
    pay_a = await initiate_payment(
        ctx,
        trip_id="trip-freeze-a",
        hold_id=hold_a["hold_id"],
        idempotency_key="pay-freeze-a-key",
    )
    pid_a = pay_a["payment_intent_id"]

    from mcp.server.mcpserver.exceptions import ToolError

    # Cross-trip check_payment_status and commit_hold must fail closed
    cross_check = await check_payment_status(ctx, trip_id="trip-freeze-b", payment_intent_id=pid_a)
    assert cross_check["success"] is False
    assert cross_check["error"] == "PAYMENT_NOT_FOUND"

    with pytest.raises(ToolError):
        await commit_hold(
            ctx,
            trip_id="trip-freeze-b",
            item_id=hold_a["hold_id"],
            idempotency_key="cross-commit-b",
            expected_version=1,
        )

    # Submit valid PIN via OOB web route and verify zero-PIN persistence across every SQLite table
    client = TestClient(create_http_app())
    submit_resp = client.post(
        f"/pay/{pid_a}/submit",
        data={"pin": "1234", "payment_method": "UPI"},
    )
    assert submit_resp.status_code == 200
    assert "Payment Confirmed" in submit_resp.text
    assert "SUCCEEDED" in submit_resp.text
    assert "1234" not in submit_resp.text

    cur = await db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [row[0] for row in await cur.fetchall()]
    assert tables
    for table_name in tables:
        col_cur = await db.execute(f"PRAGMA table_info({table_name})")
        cols = [row[1] for row in await col_cur.fetchall()]
        for col in cols:
            assert "pin" not in col.lower(), f"Column {table_name}.{col} must not store PIN"
        row_cur = await db.execute(f"SELECT * FROM {table_name}")
        for row in await row_cur.fetchall():
            for cell in tuple(row):
                assert "1234" not in str(cell), f"PIN leaked in table {table_name}"
