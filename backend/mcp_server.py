"""Typed MCP Server exposing Hear It, Pick It, Book It travel-booking tools."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator

import aiosqlite
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.db import init_db
from backend.decision import (
    NoFeasibleOptionsError,
    record_rejection_note as _record_rejection_note,
    search_top_three_options as _search_top_three_options,
)
from backend.emailer import send_confirmation_email as _send_confirmation_email
from backend.group import (
    _fetch_travelers,
    add_travelers as _add_travelers,
    compute_group_split as _compute_group_split,
    set_item_participants as _set_item_participants,
)
from backend.itinerary import (
    apply_itinerary_change as _apply_itinerary_change,
    get_itinerary_and_ledger as _get_itinerary_and_ledger,
    preview_itinerary_change as _preview_itinerary_change,
)
from backend.ledger import (
    BudgetExceededError,
    HoldExpiredError,
    IdempotencyConflictError,
    LedgerError,
    StaleVersionError,
    cancel_item as _cancel_item,
    commit_hold as _commit_hold,
    create_trip as _create_trip,
    hold_item as _hold_item,
)


@dataclass
class AppContext:
    db: aiosqlite.Connection


@asynccontextmanager
async def app_lifespan(server: MCPServer) -> AsyncIterator[AppContext]:
    db_path = os.getenv("HIPB_DB_PATH", "hipb.db")
    db = await init_db(db_path)
    try:
        yield AppContext(db=db)
    finally:
        await db.close()


mcp = MCPServer(
    name="hear-it-pick-it-book-it",
    lifespan=app_lifespan,
)


def _get_db(ctx: Context) -> aiosqlite.Connection:
    return ctx.request_context.lifespan_context.db


def _raise_tool_error(exc: Exception) -> None:
    if isinstance(exc, BudgetExceededError):
        extra = f" (shortfall_paise={exc.shortfall_paise})" if exc.shortfall_paise is not None else ""
        raise ToolError(f"Budget exceeded: {exc}{extra}") from exc
    if isinstance(exc, StaleVersionError):
        raise ToolError(f"Stale itinerary version: {exc}. Fetch latest itinerary and retry.") from exc
    if isinstance(exc, HoldExpiredError):
        raise ToolError(f"Hold expired: {exc}. Search and place a new hold.") from exc
    if isinstance(exc, NoFeasibleOptionsError):
        reasons = "; ".join(exc.dropped_reasons)
        shortfall = f" shortfall_paise={exc.shortfall_paise}." if exc.shortfall_paise is not None else ""
        raise ToolError(f"No feasible options: {exc}. Reasons: {reasons}.{shortfall}") from exc
    if isinstance(exc, IdempotencyConflictError):
        raise ToolError(f"Idempotency conflict: {exc}") from exc
    if isinstance(exc, LedgerError):
        raise ToolError(f"Ledger error: {exc}") from exc
    raise ToolError(str(exc)) from exc


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def create_trip(
    ctx: Context,
    trip_id: str,
    destination: str,
    budget_paise: int,
    idempotency_key: str,
) -> dict[str, Any]:
    """Create a new trip with an integer-paise budget and initial ledger entry."""
    try:
        return await _create_trip(_get_db(ctx), trip_id, destination, budget_paise, idempotency_key)
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        openWorldHint=False,
    )
)
async def search_top_three_options(
    ctx: Context,
    trip_id: str,
    category: str,
    destination: str,
    start_iso: str,
    end_iso: str,
    origin: str | None = None,
    nights: int = 1,
    travelers_count: int = 1,
    prefer_nonstop: bool = False,
) -> dict[str, Any]:
    """Search and rank up to 3 distinct Rule-of-Three travel options."""
    try:
        result = await _search_top_three_options(
            _get_db(ctx),
            trip_id=trip_id,
            category=category,
            destination=destination,
            start_iso=start_iso,
            end_iso=end_iso,
            origin=origin,
            nights=nights,
            travelers_count=travelers_count,
            prefer_nonstop=prefer_nonstop,
        )
        return result.model_dump()
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def record_rejection_note(
    ctx: Context,
    trip_id: str,
    category: str,
    constraint_type: str,
    field: str,
    operator: str,
    value: Any,
    raw_quote: str,
) -> dict[str, Any]:
    """Persist a spoken preference or rejection constraint for future searches."""
    try:
        return await _record_rejection_note(
            _get_db(ctx),
            trip_id=trip_id,
            category=category,
            constraint_type=constraint_type,
            field=field,
            operator=operator,
            value=value,
            raw_quote=raw_quote,
        )
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def hold_option(
    ctx: Context,
    trip_id: str,
    item_id: str,
    category: str,
    title: str,
    price_paise: int,
    cancel_fee_bps: int,
    start_iso: str,
    end_iso: str,
    ttl_seconds: int,
    idempotency_key: str,
    expected_version: int,
) -> dict[str, Any]:
    """Place a temporary hold on an itinerary option against available budget."""
    try:
        return await _hold_item(
            _get_db(ctx),
            trip_id=trip_id,
            item_id=item_id,
            category=category,
            title=title,
            price_paise=price_paise,
            cancel_fee_bps=cancel_fee_bps,
            start_iso=start_iso,
            end_iso=end_iso,
            ttl_seconds=ttl_seconds,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
        )
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def commit_hold(
    ctx: Context,
    trip_id: str,
    item_id: str,
    idempotency_key: str,
    expected_version: int,
) -> dict[str, Any]:
    """Confirm a HELD itinerary item and mint a deterministic PNR."""
    try:
        return await _commit_hold(
            _get_db(ctx),
            trip_id=trip_id,
            item_id=item_id,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
        )
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        openWorldHint=False,
    )
)
async def preview_itinerary_change(
    ctx: Context,
    trip_id: str,
    item_id: str,
    new_option_id: str | None = None,
    new_start_iso: str | None = None,
    new_end_iso: str | None = None,
    new_price_paise: int | None = None,
    change_fee_bps: int | None = None,
) -> dict[str, Any]:
    """Simulate an itinerary modification and return cost delta, fee, and dependency warnings."""
    try:
        result = await _preview_itinerary_change(
            _get_db(ctx),
            trip_id=trip_id,
            item_id=item_id,
            new_option_id=new_option_id,
            new_start_iso=new_start_iso,
            new_end_iso=new_end_iso,
            new_price_paise=new_price_paise,
            change_fee_bps=change_fee_bps,
        )
        return result.model_dump()
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def apply_itinerary_change(
    ctx: Context,
    trip_id: str,
    item_id: str,
    preview_hash: str,
    idempotency_key: str,
    expected_version: int,
    new_start_iso: str | None = None,
    new_end_iso: str | None = None,
    new_price_paise: int | None = None,
    new_title: str | None = None,
    change_fee_bps: int | None = None,
) -> dict[str, Any]:
    """Apply a previously previewed itinerary change atomically."""
    try:
        return await _apply_itinerary_change(
            _get_db(ctx),
            trip_id=trip_id,
            item_id=item_id,
            preview_hash=preview_hash,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            new_start_iso=new_start_iso,
            new_end_iso=new_end_iso,
            new_price_paise=new_price_paise,
            new_title=new_title,
            change_fee_bps=change_fee_bps,
        )
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def cancel_itinerary_item(
    ctx: Context,
    trip_id: str,
    item_id: str,
    idempotency_key: str,
    expected_version: int,
) -> dict[str, Any]:
    """Cancel a confirmed or modified itinerary item and post refund/fee entries."""
    try:
        return await _cancel_item(
            _get_db(ctx),
            trip_id=trip_id,
            item_id=item_id,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
        )
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        openWorldHint=False,
    )
)
async def get_itinerary_and_ledger(
    ctx: Context,
    trip_id: str,
) -> dict[str, Any]:
    """Read back full itinerary items, ledger summary, rejection notes, and version."""
    try:
        return await _get_itinerary_and_ledger(_get_db(ctx), trip_id=trip_id)
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def add_travelers(
    ctx: Context,
    trip_id: str,
    travelers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Add or update travelers and their split weights/personal caps for a trip."""
    try:
        return await _add_travelers(_get_db(ctx), trip_id=trip_id, travelers=travelers)
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def set_item_participants(
    ctx: Context,
    item_id: str,
    traveler_ids: list[str] | None = None,
    exclude_traveler_names: list[str] | None = None,
) -> dict[str, Any]:
    """Set who participates in an item using traveler_ids or exclude_traveler_names."""
    try:
        db = _get_db(ctx)
        included_ids = await _set_item_participants(
            db,
            item_id=item_id,
            traveler_ids=traveler_ids,
            exclude_traveler_names=exclude_traveler_names,
        )
        async with db.execute(
            "SELECT trip_id FROM itinerary_items WHERE item_id = ?",
            (item_id,),
        ) as cur:
            row = await cur.fetchone()
        trip_id = row["trip_id"]
        all_travelers = await _fetch_travelers(db, trip_id)
        included_set = set(included_ids)
        return {
            "item_id": item_id,
            "participant_ids": included_ids,
            "included_travelers": [
                {"traveler_id": t["traveler_id"], "name": t["name"]}
                for t in all_travelers
                if t["traveler_id"] in included_set
            ],
            "excluded_travelers": [
                {"traveler_id": t["traveler_id"], "name": t["name"]}
                for t in all_travelers
                if t["traveler_id"] not in included_set
            ],
        }
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        openWorldHint=False,
    )
)
async def compute_group_split(
    ctx: Context,
    trip_id: str,
) -> dict[str, Any]:
    """Compute per-traveler Hamilton splits reconciled against net_committed_paise."""
    try:
        result = await _compute_group_split(_get_db(ctx), trip_id=trip_id)
        return result.model_dump()
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def send_confirmation_email(
    ctx: Context,
    trip_id: str,
    recipient_email: str,
    idempotency_key: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send (or dry-run) a verified itinerary and Hamilton split confirmation email."""
    try:
        return await _send_confirmation_email(
            _get_db(ctx),
            trip_id=trip_id,
            recipient_email=recipient_email,
            idempotency_key=idempotency_key,
            dry_run=dry_run,
        )
    except Exception as exc:
        _raise_tool_error(exc)


if __name__ == "__main__":
    import logging
    import os
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    port = int(os.getenv("MCP_PORT", "8765"))
    app = mcp.streamable_http_app(streamable_http_path="/mcp")
    uvicorn.run(app, host="127.0.0.1", port=port)
