"""Typed MCP Server exposing Hear It, Pick It, Book It travel-booking tools."""

from __future__ import annotations

import hashlib
import html
import io
import logging
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any, AsyncIterator
from urllib.parse import quote

import aiosqlite
import qrcode
from dotenv import load_dotenv
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from backend.catalog import (
    find_catalog_flight,
    format_flight_date_fields,
    get_activities,
    get_item,
    normalize_airport_code,
    normalize_category,
)
from backend.db import init_db, reset_demo_data as _reset_demo_data
from backend.decision import (
    NoFeasibleOptionsError,
    record_rejection_note as _record_rejection_note,
    search_top_three_options as _search_top_three_options,
)
from backend.emailer import (
    _normalize_recipient_emails,
    drain_outbox_background_tasks as _drain_outbox_background_tasks,
    prepare_confirmation_email as _prepare_confirmation_email,
    schedule_outbox_dispatch as _schedule_outbox_dispatch,
    send_confirmation_email as _send_confirmation_email,
    verify_confirmation_token as _verify_confirmation_token,
    verify_confirmation_token_recipients as _verify_confirmation_token_recipients,
)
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
    VerificationError,
    _fetch_trip,
    cancel_item as _cancel_item,
    check_payment_status as _check_payment_status,
    commit_hold as _commit_hold,
    create_trip as _create_trip,
    get_oob_payment_page_data as _get_oob_payment_page_data,
    hold_item as _hold_item,
    initiate_payment as _initiate_payment,
    reject_government_id_fields as _reject_government_id_fields,
    set_category_budgets as _set_category_budgets,
    submit_oob_payment as _submit_oob_payment,
    verify_trip_code as _verify_trip_code,
)
from mcp.server.transport_security import TransportSecuritySettings

transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=False,
)

VALID_ITEM_CATEGORIES = ("FLIGHT", "TRAIN", "BUS", "HOTEL", "ACTIVITY", "TRANSFER")
load_dotenv()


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
        await _drain_outbox_background_tasks()
        await db.close()


mcp = MCPServer(
    name="hear-it-pick-it-book-it",
    lifespan=app_lifespan,
    instructions=(
        "Hear It, Pick It, Book It voice-first travel booking workflow:\n"
        "- Always generate a unique trip_id per new trip (never reuse example IDs).\n"
        "- Mandatory Rule: Before searching for outbound transport (FLIGHT, TRAIN, BUS), you MUST explicitly "
        "ask the user whether they want to depart on the trip start date (morning/afternoon/evening) or the evening before.\n"
        "- Follow the required sequence: create_trip -> add_travelers -> "
        "search_top_three_options -> hold_option -> initiate_payment -> check_payment_status -> commit_hold.\n"
        "- NEVER ask the user for their UPI PIN or card PIN in chat/voice; present the payment_url / QR code from initiate_payment so they can pay out-of-band.\n"
        "- All monetary amounts are exact integer paise (1 INR = 100 paise).\n"
        "- Always surface cancellation_policy_text to the user before or upon confirming any booking.\n"
        "- For round trips, search and book the return leg (destination -> origin on end_date) "
        "before prepare_confirmation_email -> send_confirmation_email.\n"
        "- For modifications, always call preview_itinerary_change first and pass its "
        "preview_hash to apply_itinerary_change."
    ),
)


def _format_whole_rupees_str(paise: int) -> str:
    """Format integer paise as an integer rupee string with zero decimal fractions."""
    p = int(paise)
    sign = "-" if p < 0 else ""
    whole = abs(p) // 100 if (abs(p) % 100 == 0) else int(round(abs(p) / 100.0))
    return f"{sign}₹{whole:,}"


def _sanitize_rupee_fields(obj: Any) -> Any:
    """Recursively ensure *_rupees fields paired with *_paise fields contain whole-rupee strings."""
    if isinstance(obj, list):
        return [_sanitize_rupee_fields(item) for item in obj]
    if not isinstance(obj, dict):
        return obj
    cleaned: dict[str, Any] = {}
    for k, v in obj.items():
        cleaned[k] = _sanitize_rupee_fields(v)
    for k, v in list(cleaned.items()):
        if k.endswith("_paise") and isinstance(v, int):
            rkey = f"{k[:-6]}_rupees"
            if rkey in cleaned or k in ("price_paise", "total_price_paise", "available_paise"):
                cleaned[rkey] = _format_whole_rupees_str(v)
    return cleaned


def _get_db(ctx: Context) -> aiosqlite.Connection:
    return ctx.request_context.lifespan_context.db


logger = logging.getLogger("hipb.mcp_server")

_SENSITIVE_TOKEN_RE = re.compile(
    r"(?i)("
    r"bearer\s+[A-Za-z0-9._\-]+"
    r"|\b(?:re|gsk|sk|rk|pk|lk|whsec)_[A-Za-z0-9_\-]{6,}"
    r"|\bsk-[A-Za-z0-9_\-]{6,}"
    r"|\bxkeysib-[A-Za-z0-9_\-]{6,}"
    r"|\bAIza[0-9A-Za-z\-_]{10,}"
    r"|\b(?:api-key|BREVO_API_KEY|RESEND_API_KEY|GROQ_API_KEY|LIVEKIT_API_SECRET|HIPB_EMAIL_TOKEN_SECRET|verification_code|code_hash|code_salt)\s*[:=]\s*\S+"
    r")"
)
_SENSITIVE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n\s]+\\)*[^\\/:*?\"<>|\r\n\s]*"
    r"|/(?:Users|home|app|tmp|var|etc|opt|srv|root)/[^\s'\",;)]+"
    r"|\b[^\s'\",;)]+\.(?:db|sqlite|sqlite3)\b)"
)
_SENSITIVE_GOV_ID_RE = re.compile(r"\b\d{4}[\s\-]\d{4}[\s\-]\d{4}\b|\b\d{12}\b")


def _redact_sensitive_text(text: str) -> str:
    redacted = _SENSITIVE_TOKEN_RE.sub("[REDACTED_SECRET]", str(text))
    redacted = _SENSITIVE_PATH_RE.sub("[REDACTED_PATH]", redacted)
    redacted = _SENSITIVE_GOV_ID_RE.sub("[REDACTED_ID]", redacted)
    return redacted


def _raise_tool_error(exc: Exception) -> None:
    if isinstance(exc, BudgetExceededError):
        extra = f" Shortfall: {exc.shortfall_paise} paise." if exc.shortfall_paise is not None else ""
        raise ToolError(f"Budget exceeded: {_redact_sensitive_text(str(exc))}.{extra}") from exc
    if isinstance(exc, StaleVersionError):
        raise ToolError(
            f"Stale itinerary version: {_redact_sensitive_text(str(exc))}. Call get_itinerary_and_ledger to get the latest itinerary_version and retry."
        ) from exc
    if isinstance(exc, HoldExpiredError):
        raise ToolError(
            f"Hold expired: {_redact_sensitive_text(str(exc))}. Call search_top_three_options and hold_option to place a new hold."
        ) from exc
    if isinstance(exc, NoFeasibleOptionsError):
        reasons = (
            "; ".join(_redact_sensitive_text(r) for r in exc.dropped_reasons)
            if exc.dropped_reasons
            else "constraints matched zero options"
        )
        shortfall = (
            f" Budget shortfall: {exc.shortfall_paise} paise."
            if exc.shortfall_paise is not None
            else ""
        )
        raise ToolError(
            f"No feasible options found (screened {exc.screened_count}): {_redact_sensitive_text(str(exc))}. "
            f"Reasons: {reasons}.{shortfall}"
        ) from exc
    if isinstance(exc, IdempotencyConflictError):
        raise ToolError(
            f"Idempotency conflict: {_redact_sensitive_text(str(exc))}. Use a fresh idempotency_key for a new operation."
        ) from exc
    if isinstance(exc, VerificationError):
        raise ToolError(f"Verification failed: {_redact_sensitive_text(str(exc))}") from exc
    if isinstance(exc, LedgerError):
        raise ToolError(f"Booking/ledger error: {_redact_sensitive_text(str(exc))}") from exc
    if isinstance(exc, ValueError):
        raise ToolError(f"Invalid input: {_redact_sensitive_text(str(exc))}") from exc
    if isinstance(exc, sqlite3.IntegrityError):
        logger.warning("Database constraint error: %s", _redact_sensitive_text(str(exc)))
        raise ToolError(
            "Database constraint error: request violates a data integrity or trip-scoping rule."
        ) from exc
    if isinstance(exc, sqlite3.Error):
        logger.error("Database internal error: %s", _redact_sensitive_text(str(exc)))
        raise ToolError("Internal database error while processing the request.") from exc
    logger.exception(
        "Unexpected MCP tool error (%s): %s",
        type(exc).__name__,
        _redact_sensitive_text(str(exc)),
    )
    raise ToolError("Unexpected internal error while processing the request.") from exc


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
    trip_id: Annotated[str, Field(description="Fresh, unique identifier for each new trip (e.g. 'trip-goa-a1b2c3'); never reuse 'trip-goa-01' across separate trips.")],
    destination: Annotated[str, Field(description="Destination city or code (e.g. 'Goa', 'Jaipur', 'Kochi', 'Coorg').")],
    budget_paise: Annotated[int, Field(description="Total trip budget in integer paise (1 INR = 100 paise, e.g. 3500000 for 35,000 INR).")],
    idempotency_key: Annotated[str, Field(description="Unique deterministic key to prevent duplicate trip creation on retries.")],
    verification_code: Annotated[str | None, Field(description="Optional short trip-scoped verification passcode (4-16 characters; never Aadhaar or passport numbers).")] = None,
) -> dict[str, Any]:
    """Create a new trip with a unique trip_id, exact integer-paise budget, and initial BUDGET_INIT ledger entry.

    Always supply a fresh unique trip_id for every new trip. Returns the persisted trip record, itinerary_version (starting at 1), and initial ledger summary.
    """
    try:
        return _sanitize_rupee_fields(
            await _create_trip(
                _get_db(ctx),
                trip_id,
                destination,
                budget_paise,
                idempotency_key,
                verification_code=verification_code,
            )
        )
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
    trip_id: Annotated[str, Field(description="Existing trip_id created via create_trip.")],
    category: Annotated[str, Field(description="Category to search: FLIGHT, TRAIN, BUS, HOTEL, ACTIVITY, or TRANSFER.")],
    destination: Annotated[str, Field(description="Destination city or code (e.g. 'Goa', 'Panaji', 'Jaipur').")],
    start_iso: Annotated[str, Field(description="ISO-8601 start date/time (e.g. '2026-12-10T00:00:00+05:30').")],
    end_iso: Annotated[str, Field(description="ISO-8601 end date/time (e.g. '2026-12-12T23:59:00+05:30').")],
    origin: Annotated[str | None, Field(description="Origin city or airport code for FLIGHT/TRAIN/BUS (e.g. 'Bengaluru' or 'BLR').")] = None,
    nights: Annotated[int, Field(description="Number of nights for HOTEL searches (defaults to 1).")] = 1,
    travelers_count: Annotated[int, Field(description="Number of travelers for FLIGHT/TRAIN/BUS/ACTIVITY pricing (if omitted or 1, automatically uses the trip's recorded travelers count when > 1).")] = 1,
    prefer_nonstop: Annotated[bool, Field(description="Whether to boost nonstop options in Balanced ranking.")] = False,
    time_window: Annotated[str | None, Field(description="Optional departure time window for FLIGHT/TRAIN/BUS: 'morning' (05:00-11:59), 'afternoon' (12:00-16:59), 'evening' (17:00-21:59), or 'late_night' (22:00-04:59). Relaxes gracefully with fallback metadata if the mode has no departures in that window.")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Search the catalog and return at most 3 ranked Rule-of-Three options (best_value, balanced, convenience).

    Precondition: departure_date (in start_iso/end_iso) must match the user's explicit preference (depart on trip start date with morning/afternoon/evening timing vs. the evening before), never assumed.
    Automatically filters out options exceeding available_paise, honors saved rejection_notes, prevents overlapping activities, and relaxes time_window gracefully with fallback_reason and alternative_modes_in_window when an intentional mode gap is hit.
    Always speak the departure date and the exact arrival airport (e.g. Dabolim GOI vs Mopa GOX) when presenting flight choices.
    """
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        result = await _search_top_three_options(
            db,
            trip_id=trip_id,
            category=category,
            destination=destination,
            start_iso=start_iso,
            end_iso=end_iso,
            origin=origin,
            nights=nights,
            travelers_count=travelers_count,
            prefer_nonstop=prefer_nonstop,
            time_window=time_window,
            allow_over_budget_fallback=True,
        )
        payload = result.model_dump()
        cat_norm = normalize_category(category)
        if cat_norm == "FLIGHT":
            dep_date_str = start_iso.split("T", 1)[0]
            for opt in payload.get("options", []):
                flight_item = find_catalog_flight(
                    option_id=opt.get("option_id"),
                    title=opt.get("title"),
                    destination=destination,
                    origin=origin,
                    departure_date=dep_date_str,
                )
                dep_hr = flight_item.get("departure_hour") if flight_item else None
                dur_mins = flight_item.get("duration_mins") if flight_item else None
                date_fields = format_flight_date_fields(
                    start_iso,
                    dep_hour=dep_hr,
                    duration_mins=dur_mins,
                )
                opt["departure_date"] = date_fields["departure_date"]
                opt["departure_date_str"] = date_fields["departure_date_str"]
                opt["departure_time"] = date_fields["departure_time"]
                if "arrival_time" in date_fields:
                    opt["arrival_time"] = date_fields["arrival_time"]
                if flight_item:
                    opt["origin_airport_code"] = flight_item["origin_airport_code"]
                    opt["origin_airport"] = flight_item["origin_airport"]
                    opt["destination_airport_code"] = flight_item["destination_airport_code"]
                    opt["destination_airport"] = flight_item["destination_airport"]
                    opt["arrival_airport"] = flight_item["arrival_airport"]
                    opt["airport_code"] = flight_item["airport_code"]
                    opt["arrival_airport_code"] = flight_item["arrival_airport_code"]
                    opt["arrival_airport_name"] = flight_item["arrival_airport_name"]
                    opt["display_name"] = flight_item["display_name"]
                    opt["route_tag"] = (
                        f"{flight_item['origin_airport_code']}:"
                        f"{flight_item['destination_airport_code']}:"
                        f"{dep_date_str}:{flight_item['flight_number']}"
                    )
                    opt["item_id"] = opt["option_id"]
        elif cat_norm in ("TRAIN", "BUS"):
            for opt in payload.get("options", []):
                svc_item = get_item(str(opt.get("option_id", "")))
                if svc_item:
                    opt["departure_date"] = svc_item["departure_date"]
                    opt["departure_date_str"] = svc_item["departure_date_str"]
                    opt["departure_time"] = svc_item["departure_time"]
                    opt["arrival_time"] = svc_item["arrival_time"]
                    opt["route_tag"] = svc_item["route_tag"]
                    opt["time_window"] = svc_item["time_window"]
                opt["item_id"] = opt["option_id"]
        elif cat_norm == "HOTEL":
            for opt in payload.get("options", []):
                opt["pricing_basis"] = "total_for_all_travelers"
                opt["nights"] = nights
        elif cat_norm == "ACTIVITY":
            acts_by_id = {a["option_id"]: a for a in get_activities(destination)}
            for opt in payload.get("options", []):
                act = acts_by_id.get(opt.get("option_id"))
                if act:
                    opt["category"] = "ACTIVITY"
                    opt["start_time"] = act["start_time"]
                    opt["end_time"] = act["end_time"]
                    opt["duration_mins"] = act["duration_mins"]
        return _sanitize_rupee_fields(payload)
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    category: Annotated[str, Field(description="Target category (FLIGHT, TRAIN, BUS, HOTEL, ACTIVITY, TRANSFER, or ALL).")],
    constraint_type: Annotated[str, Field(description="'hard_filter' (excludes non-matching items) or 'soft_penalty' (lowers rank only).")],
    field: Annotated[str, Field(description="Item field to check (e.g. 'departure_hour', 'property_type', 'locality', 'amenities', 'rating').")],
    operator: Annotated[str, Field(description="Comparison operator: gt, gte, lt, lte, eq, neq, not_in, or contains.")],
    value: Annotated[Any, Field(description="Target value that acceptable items must satisfy (e.g. 8.0 for departure_hour >= 8.0, or 'Panaji' for locality == 'Panaji').")],
    raw_quote: Annotated[str, Field(description="Human-readable summary of the constraint (e.g. 'no flights before 8 AM').")],
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Persist a user preference or rejection constraint so future searches honor it automatically.

    Call this immediately when the user rejects an option or states a time, locality, or property constraint, then re-call search_top_three_options.
    """
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        _reject_government_id_fields({"value": value, "raw_quote": raw_quote})
        return await _record_rejection_note(
            db,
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    item_id: Annotated[str, Field(description="Unique item_id to assign to this booking (also returned as hold_id).")],
    category: Annotated[str, Field(description="Item category: FLIGHT, TRAIN, BUS, HOTEL, ACTIVITY, or TRANSFER.")],
    title: Annotated[str, Field(description="Display title of the selected option from search_top_three_options.")],
    price_paise: Annotated[int, Field(description="Exact total_price_paise from search_top_three_options (integer paise).")],
    cancel_fee_bps: Annotated[int, Field(description="Cancellation fee in basis points (e.g. 1000 = 10%).")],
    start_iso: Annotated[str, Field(description="ISO-8601 start date/time for the booked item.")],
    end_iso: Annotated[str, Field(description="ISO-8601 end date/time for the booked item.")],
    ttl_seconds: Annotated[int, Field(description="Hold expiration window in seconds (e.g. 300 for 5 minutes).")],
    idempotency_key: Annotated[str, Field(description="Unique deterministic key for this hold request.")],
    expected_version: Annotated[int, Field(description="Current trip itinerary_version for optimistic concurrency control.")],
    origin: Annotated[str | None, Field(description="Optional origin city or IATA code (e.g. 'BLR') from search_top_three_options.")] = None,
    destination: Annotated[str | None, Field(description="Optional destination city or IATA code (e.g. 'GOI', 'GOX', 'Goa') from search_top_three_options.")] = None,
    option_id: Annotated[str | None, Field(description="Optional exact option_id from search_top_three_options (e.g. 'FLI:BLR:GOX:2026-12-13:AI-840').")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Place a temporary budget hold on an option (Step 1 of two-step booking).

    Creates a temporary hold; call commit_hold next with the returned hold_id (item_id), updated expected_version, and a unique idempotency_key to finalize booking and get a PNR.
    Pass the selected option_id (and origin/destination for FLIGHTs) so the exact corridor is preserved.
    Always speak the departure date and the exact arrival airport (e.g. Dabolim GOI vs Mopa GOX) when presenting flight choices.
    """
    try:
        cat = normalize_category(category)
        if cat not in VALID_ITEM_CATEGORIES:
            raise LedgerError(
                f"Invalid category {category!r}. Must be one of {', '.join(VALID_ITEM_CATEGORIES)}."
            )
        db = _get_db(ctx)
        trip_record = await _fetch_trip(db, trip_id)
        await _verify_trip_code(db, trip_id, verification_code)
        flight_item: dict[str, Any] | None = None
        hold_metadata: dict[str, Any] | None = None
        if cat == "FLIGHT":
            trip_dest = trip_record["destination"]
            async with db.execute(
                "SELECT COUNT(*) AS cnt FROM travelers WHERE trip_id = ?",
                (trip_id,),
            ) as cur:
                pax_row = await cur.fetchone()
            pax_cnt = max(1, int(pax_row["cnt"])) if pax_row is not None else 1
            lookup_id = option_id or item_id
            eff_origin = origin
            eff_dest = destination or trip_dest
            if lookup_id and lookup_id.strip().upper().startswith("FLI:"):
                flight_item = get_item(lookup_id)
                if flight_item is not None and (origin is not None or destination is not None):
                    if origin is not None and flight_item["origin_airport_code"] != normalize_airport_code(origin):
                        flight_item = None
                    elif destination is not None:
                        _, allowed_dests = (
                            ("GOA", {"GOI", "GOX"})
                            if normalize_airport_code(destination) == "GOA"
                            else (normalize_airport_code(destination), {normalize_airport_code(destination)})
                        )
                        if flight_item["destination_airport_code"] not in allowed_dests:
                            flight_item = None
            else:
                if eff_origin is None and destination is None and trip_dest is not None:
                    import json as _json

                    async with db.execute(
                        "SELECT start_iso, metadata_json FROM itinerary_items "
                        "WHERE trip_id = ? AND category = 'FLIGHT' "
                        "AND status IN ('HELD', 'CONFIRMED', 'MODIFIED') ORDER BY start_iso ASC",
                        (trip_id,),
                    ) as cur:
                        prior_flights = await cur.fetchall()
                    trip_dest_code = normalize_airport_code(trip_dest)
                    trip_dest_set = {"GOI", "GOX"} if trip_dest_code == "GOA" else {trip_dest_code}
                    for pf in prior_flights:
                        if str(pf["start_iso"]) < start_iso:
                            pf_meta = _json.loads(pf["metadata_json"] or "{}")
                            pf_orig = pf_meta.get("origin_airport_code")
                            pf_dest = pf_meta.get("destination_airport_code")
                            if pf_orig and pf_dest and pf_dest in trip_dest_set:
                                eff_origin = pf_dest
                                eff_dest = pf_orig
                                break
                flight_item = find_catalog_flight(
                    option_id=lookup_id,
                    title=title,
                    destination=eff_dest,
                    origin=eff_origin,
                    departure_date=start_iso.split("T", 1)[0],
                    price_paise=price_paise,
                    travelers_count=pax_cnt,
                )
            if flight_item:
                eff_route_tag = (
                    f"{flight_item['origin_airport_code']}:"
                    f"{flight_item['destination_airport_code']}:"
                    f"{start_iso.split('T', 1)[0]}:{flight_item['flight_number']}"
                )
                flight_item["route_tag"] = eff_route_tag
                hold_metadata = {
                    "origin_airport_code": flight_item["origin_airport_code"],
                    "origin_airport": flight_item["origin_airport"],
                    "destination_airport_code": flight_item["destination_airport_code"],
                    "destination_airport": flight_item["destination_airport"],
                    "arrival_airport": flight_item["arrival_airport"],
                    "airport_code": flight_item["airport_code"],
                    "arrival_airport_code": flight_item["arrival_airport_code"],
                    "arrival_airport_name": flight_item["arrival_airport_name"],
                    "display_name": flight_item["display_name"],
                    "route_tag": eff_route_tag,
                    "route_seed": eff_route_tag,
                }

        res = await _hold_item(
            db,
            trip_id=trip_id,
            item_id=item_id,
            category=cat,
            title=title,
            price_paise=price_paise,
            cancel_fee_bps=cancel_fee_bps,
            start_iso=start_iso,
            end_iso=end_iso,
            ttl_seconds=ttl_seconds,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            metadata=hold_metadata,
            verification_code=verification_code,
        )
        fee_bps = int(res["item"]["cancel_fee_bps"])
        res["hold_id"] = res["item"]["item_id"]
        res["price_rupees"] = res["item"]["price_rupees"]
        res["available_rupees"] = res["ledger"]["available_rupees"]
        res["cancellation_policy_text"] = (
            "Free cancellation"
            if fee_bps == 0
            else f"{fee_bps / 100:g}% cancellation fee"
        )
        date_fields = format_flight_date_fields(res["item"]["start_iso"])
        res["departure_date"] = date_fields["departure_date"]
        res["departure_time"] = date_fields["departure_time"]
        res["departure_date_str"] = date_fields["departure_date_str"]
        res["arrival_time"] = format_flight_date_fields(res["item"]["end_iso"])["departure_time_iso"]
        if cat == "FLIGHT" and flight_item:
            res["origin_airport_code"] = flight_item["origin_airport_code"]
            res["origin_airport"] = flight_item["origin_airport"]
            res["destination_airport_code"] = flight_item["destination_airport_code"]
            res["destination_airport"] = flight_item["destination_airport"]
            res["arrival_airport"] = flight_item["arrival_airport"]
            res["airport_code"] = flight_item["airport_code"]
            res["arrival_airport_code"] = flight_item["arrival_airport_code"]
            res["arrival_airport_name"] = flight_item["arrival_airport_name"]
            res["display_name"] = flight_item["display_name"]
            res["route_tag"] = flight_item["route_tag"]
        return _sanitize_rupee_fields(res)
    except Exception as exc:
        _raise_tool_error(exc)


def _generate_unicode_qr(url: str) -> str:
    """Render a compact Unicode half-block QR code for monospace fenced code blocks."""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue()


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def initiate_payment(
    ctx: Context,
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    hold_id: Annotated[str, Field(description="Active HELD item_id / hold_id returned by hold_option.")],
    idempotency_key: Annotated[str | None, Field(description="Optional unique deterministic key to avoid duplicate payment intents on retries.")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Initiate an Out-of-Band (OOB) payment checkout URL and QR code for an active hold without ever collecting the user's PIN."""
    try:
        res = await _initiate_payment(
            _get_db(ctx),
            trip_id=trip_id,
            hold_id=hold_id,
            idempotency_key=idempotency_key,
            verification_code=verification_code,
        )
        if res.get("success"):
            base_url = (
                os.getenv("PUBLIC_BASE_URL", "http://localhost:8765").strip().rstrip("/")
                or "http://localhost:8765"
            )
            intent_id = str(res["payment_intent_id"])
            payment_url = f"{base_url}/pay/{intent_id}"
            qr_text = _generate_unicode_qr(payment_url)
            qr_code_url = (
                "https://api.qrserver.com/v1/create-qr-code/?size=220x220&data="
                + quote(payment_url, safe="")
            )
            res["payment_url"] = payment_url
            res["qr_code_text"] = qr_text
            res["qr_code_url"] = qr_code_url
            res["assistant_instruction"] = (
                "Display the clickable payment_url AND render qr_code_text verbatim inside "
                "a plain fenced code block (```) without altering any spaces or line breaks "
                "so the user can scan it. Wait for the user to complete payment on the "
                "webpage, then call check_payment_status before commit_hold."
            )
        return _sanitize_rupee_fields(res)
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def check_payment_status(
    ctx: Context,
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    payment_intent_id: Annotated[str, Field(description="Payment intent ID returned by initiate_payment.")],
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Check the current Out-of-Band payment status (AWAITING_PAYMENT, SUCCEEDED, DECLINED) strictly scoped to (trip_id, payment_intent_id)."""
    try:
        res = await _check_payment_status(
            _get_db(ctx),
            trip_id=trip_id,
            payment_intent_id=payment_intent_id,
            verification_code=verification_code,
        )
        return _sanitize_rupee_fields(res)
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    item_id: Annotated[str, Field(description="The item_id / hold_id returned by hold_option.")],
    idempotency_key: Annotated[str, Field(description="Unique deterministic key so repeated confirmations never double-book.")],
    expected_version: Annotated[int, Field(description="Latest trip itinerary_version returned by hold_option.")],
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
    recipient_email: Annotated[str | None, Field(description="Optional confirmed recipient email to enqueue in receipt_outbox.")] = None,
) -> dict[str, Any]:
    """Finalize a HELD item into a CONFIRMED booking (Step 2 of two-step booking) and mint a unique PNR.

    Requires a prior SUCCEEDED Out-of-Band payment completed by the user via payment_url / QR code (verified via check_payment_status); releases the hold, debits the ledger, enqueues receipt_outbox atomically, increments itinerary_version, and returns the verified item (with PNR), receipt payload, and updated ledger summary.
    """
    try:
        db = _get_db(ctx)
        res = await _commit_hold(
            db,
            trip_id=trip_id,
            item_id=item_id,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            verification_code=verification_code,
            recipient_email=recipient_email,
        )
        if res.get("success") is False:
            return res
        outbox = res.get("receipt_outbox")
        if (
            outbox is not None
            and outbox.get("status") == "PENDING"
            and os.getenv("HIPB_OUTBOX_AUTO_DISPATCH", "0").strip() == "1"
        ):
            _schedule_outbox_dispatch(db, trip_id, outbox["outbox_id"])
        fee_bps = int(res["item"]["cancel_fee_bps"])
        res["cancellation_policy_text"] = (
            "Free cancellation"
            if fee_bps == 0
            else f"{fee_bps / 100:g}% cancellation fee"
        )
        return _sanitize_rupee_fields(res)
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    item_id: Annotated[str, Field(description="Confirmed or modified item_id to simulate changing.")],
    new_option_id: Annotated[str | None, Field(description="Optional replacement option_id from catalog.")] = None,
    new_start_iso: Annotated[str | None, Field(description="Optional new ISO-8601 start date/time.")] = None,
    new_end_iso: Annotated[str | None, Field(description="Optional new ISO-8601 end date/time.")] = None,
    new_price_paise: Annotated[int | None, Field(description="Optional new total price in integer paise.")] = None,
    change_fee_bps: Annotated[int | None, Field(description="Optional override fee in basis points; defaults to item's cancel_fee_bps.")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Read-only simulation of modifying a booked item (Step 1 of two-step change flow).

    Computes exact fare delta, modification fee, projected budget, and linked dependency warnings (such as orphaned activities or transfer pickup shifts), returning a preview_hash for apply_itinerary_change.
    """
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        result = await _preview_itinerary_change(
            db,
            trip_id=trip_id,
            item_id=item_id,
            new_option_id=new_option_id,
            new_start_iso=new_start_iso,
            new_end_iso=new_end_iso,
            new_price_paise=new_price_paise,
            change_fee_bps=change_fee_bps,
        )
        return _sanitize_rupee_fields(result.model_dump())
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    item_id: Annotated[str, Field(description="Confirmed or modified item_id being updated.")],
    preview_hash: Annotated[str, Field(description="Exact preview_hash returned by preview_itinerary_change.")],
    idempotency_key: Annotated[str, Field(description="Unique deterministic key for this modification.")],
    expected_version: Annotated[int, Field(description="expected_version returned by preview_itinerary_change.")],
    new_start_iso: Annotated[str | None, Field(description="Must match the new_start_iso passed to preview_itinerary_change.")] = None,
    new_end_iso: Annotated[str | None, Field(description="Must match the new_end_iso passed to preview_itinerary_change.")] = None,
    new_price_paise: Annotated[int | None, Field(description="Must match the new_price_paise passed to preview_itinerary_change.")] = None,
    new_title: Annotated[str | None, Field(description="Optional updated display title.")] = None,
    change_fee_bps: Annotated[int | None, Field(description="Must match change_fee_bps passed to preview_itinerary_change.")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Atomically apply a previewed itinerary modification (Step 2 of two-step change flow).

    Verifies preview_hash and expected_version, posts immutable MODIFY_DEBIT/MODIFY_REFUND and CANCEL_FEE ledger entries, and returns the updated item and ledger summary.
    """
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        return _sanitize_rupee_fields(
            await _apply_itinerary_change(
                db,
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    item_id: Annotated[str, Field(description="Confirmed or modified item_id to cancel.")],
    idempotency_key: Annotated[str, Field(description="Unique deterministic key for this cancellation.")],
    expected_version: Annotated[int, Field(description="Latest trip itinerary_version.")],
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Cancel a confirmed or modified item, posting paired CANCEL_REFUND and CANCEL_FEE ledger entries.

    Returns the cancelled item and updated ledger summary showing net_committed_paise, total_fees_paise, and available_paise.
    """
    try:
        return _sanitize_rupee_fields(
            await _cancel_item(
                _get_db(ctx),
                trip_id=trip_id,
                item_id=item_id,
                idempotency_key=idempotency_key,
                expected_version=expected_version,
                verification_code=verification_code,
            )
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Read back the authoritative itinerary items, computed ledger summary, active rejection notes, and itinerary_version."""
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        return _sanitize_rupee_fields(await _get_itinerary_and_ledger(db, trip_id=trip_id))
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    travelers: Annotated[
        list[dict[str, Any]],
        Field(description="List of traveler dicts with traveler_id, name, email, optional split_weight (default 1), max_personal_budget_paise, and preferences."),
    ],
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> list[dict[str, Any]]:
    """Add or update travelers and their split weights, personal budget caps, or preferences for a trip."""
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        for t in travelers:
            _reject_government_id_fields(t)
        return await _add_travelers(db, trip_id=trip_id, travelers=travelers)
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
    item_id: Annotated[str, Field(description="Existing item_id (activity, hotel, etc.) to update participants for.")],
    traveler_ids: Annotated[list[str] | None, Field(description="Explicit list of participating traveler_ids.")] = None,
    exclude_traveler_names: Annotated[list[str] | None, Field(description="Names of travelers opting out (matched case-insensitively/fuzzily against trip travelers).")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
    trip_id: Annotated[str | None, Field(description="Optional owning trip_id to enforce strict (trip_id, item_id) ownership.")] = None,
) -> dict[str, Any]:
    """Set who participates in an item so opted-out travelers are excluded from its split.

    Pass either traveler_ids or exclude_traveler_names; returns participant_ids, included_travelers, and excluded_travelers.
    """
    try:
        db = _get_db(ctx)
        if trip_id is not None:
            if not isinstance(trip_id, str) or not trip_id.strip():
                raise LedgerError("trip_id must be a non-empty string")
            await _fetch_trip(db, trip_id)
        async with db.execute(
            "SELECT trip_id FROM itinerary_items WHERE item_id = ?",
            (item_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None or (trip_id is not None and row["trip_id"] != trip_id):
            scope_note = f" for trip {trip_id}" if trip_id is not None else ""
            raise LedgerError(f"Item {item_id} not found{scope_note}")
        owning_trip_id = row["trip_id"]
        await _verify_trip_code(db, owning_trip_id, verification_code)
        included_ids = await _set_item_participants(
            db,
            item_id=item_id,
            traveler_ids=traveler_ids,
            exclude_traveler_names=exclude_traveler_names,
        )
        all_travelers = await _fetch_travelers(db, owning_trip_id)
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
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def set_category_budgets(
    ctx: Context,
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    category_budgets_rupees: Annotated[
        dict[str, float | int],
        Field(description="Map of category (FLIGHT, TRAIN, BUS, HOTEL, ACTIVITY, TRANSFER) to max budget in rupees (e.g. {'FLIGHT': 15000, 'HOTEL': 12000})."),
    ],
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Set per-category max budget caps in rupees so searches filter out options above each category's cap."""
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        return await _set_category_budgets(
            db,
            trip_id=trip_id,
            category_budgets_rupees=category_budgets_rupees,
        )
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    redistribute_cap_overflow: Annotated[
        bool,
        Field(description="If True, cap any traveler exceeding max_personal_budget_paise and redistribute overflow across uncapped travelers using Hamilton's method."),
    ] = True,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
) -> dict[str, Any]:
    """Compute per-traveler integer-paise Hamilton splits reconciled exactly against net_committed_paise."""
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        result = await _compute_group_split(
            db,
            trip_id=trip_id,
            redistribute_cap_overflow=redistribute_cap_overflow,
        )
        return _sanitize_rupee_fields(result.model_dump())
    except Exception as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        openWorldHint=False,
    )
)
async def prepare_confirmation_email(
    ctx: Context,
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    recipient_email: Annotated[str | list[str] | None, Field(description="Recipient email address (or list/comma-separated addresses) provided by the user (placeholder domains like example.com are rejected).")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
    recipient_emails: Annotated[list[str] | None, Field(description="Optional list of recipient email addresses for multi-recipient confirmation receipts.")] = None,
) -> dict[str, Any]:
    """Step 1 of 2-step email confirmation: validate 1+ recipient email addresses and return a confirmation_token.

    Spell out the returned recipient email(s) to the user and wait for an explicit Yes before calling send_confirmation_email with the returned confirmation_token.
    """
    try:
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        return await _prepare_confirmation_email(
            db,
            trip_id=trip_id,
            recipient_email=recipient_email,
            recipient_emails=recipient_emails,
        )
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
    trip_id: Annotated[str, Field(description="Existing trip_id.")],
    confirmation_token: Annotated[str | None, Field(description="Signed confirmation_token returned by prepare_confirmation_email after the user confirmed the email address(es).")] = None,
    idempotency_key: Annotated[str | None, Field(description="Optional unique deterministic key to prevent duplicate sends; defaults to confirmation_token or deterministic recipient key.")] = None,
    verification_code: Annotated[str | None, Field(description="Trip-scoped verification passcode if configured on create_trip.")] = None,
    recipient_emails: Annotated[list[str] | None, Field(description="Optional list of confirmed recipient email addresses.")] = None,
    to_email: Annotated[str | list[str] | None, Field(description="Optional single or list of recipient email addresses (backward compatible).")] = None,
) -> dict[str, Any]:
    """Step 2 of 2-step email confirmation: send the trip itinerary + Hamilton split receipt via Brevo HTTPS (with in-session fallback)."""
    try:
        if idempotency_key is not None and not str(idempotency_key).strip():
            raise ValueError("idempotency_key must be non-empty when provided")
        db = _get_db(ctx)
        await _verify_trip_code(db, trip_id, verification_code)
        if confirmation_token is not None:
            resolved_recipients = _verify_confirmation_token_recipients(trip_id, confirmation_token)
            if recipient_emails is not None or to_email is not None:
                extra = _normalize_recipient_emails(recipient_emails=recipient_emails, to_email=to_email)
                resolved_recipients = _normalize_recipient_emails(
                    recipient_emails=resolved_recipients + extra
                )
        elif recipient_emails is not None or to_email is not None:
            resolved_recipients = _normalize_recipient_emails(
                recipient_emails=recipient_emails, to_email=to_email
            )
        else:
            raise LedgerError("Invalid confirmation_token. Call prepare_confirmation_email first.")

        eff_key = idempotency_key or confirmation_token or (
            "rcpt-" + hashlib.sha256(f"{trip_id}:{','.join(resolved_recipients)}".encode("utf-8")).hexdigest()[:12]
        )
        return await _send_confirmation_email(
            db,
            trip_id=trip_id,
            recipient_emails=resolved_recipients,
            idempotency_key=eff_key,
            dry_run=False,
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
async def reset_demo_data(
    ctx: Context,
) -> dict[str, Any]:
    """ADMIN/JUDGE ONLY: Wipe all demo trips, bookings, ledger entries, rejection notes, travelers, and receipts, and re-initialize the SQLite schema. Never call this during a normal user conversation."""
    try:
        return await _reset_demo_data(_get_db(ctx))
    except Exception as exc:
        _raise_tool_error(exc)


async def _open_http_db() -> aiosqlite.Connection:
    """Open configured SQLite WAL DB for Out-of-Band HTTP payment routes."""
    db_path = os.getenv("HIPB_DB_PATH", "hipb.db")
    return await init_db(db_path)


def _format_oob_inr(amount_paise: int) -> str:
    """Format exact integer paise cleanly as INR string for checkout HTML."""
    p = int(amount_paise)
    if p % 100 == 0:
        return _format_whole_rupees_str(p)
    return f"₹{p // 100:,}.{abs(p) % 100:02d}"


def _render_oob_html(title: str, body_html: str) -> str:
    safe_title = html.escape(title)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{safe_title}</title>
  <style>
    :root {{ color-scheme: light; }}
    body {{
      margin: 0;
      padding: 24px 16px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #f4f6fb;
      color: #141b2d;
      display: flex;
      justify-content: center;
      align-items: center;
      min-height: calc(100vh - 48px);
    }}
    .card {{
      width: 100%;
      max-width: 420px;
      background: #ffffff;
      border-radius: 16px;
      padding: 24px;
      box-shadow: 0 10px 30px rgba(15, 23, 42, 0.08);
      border: 1px solid #e5e9f2;
    }}
    .merchant {{
      font-size: 13px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: #3b5bfd;
      margin-bottom: 6px;
    }}
    h1 {{
      font-size: 20px;
      margin: 0 0 8px 0;
    }}
    .amount {{
      font-size: 32px;
      font-weight: 800;
      margin: 12px 0;
      color: #0f172a;
    }}
    .meta {{
      font-size: 14px;
      color: #475569;
      margin-bottom: 18px;
      line-height: 1.45;
    }}
    label {{
      display: block;
      font-size: 13px;
      font-weight: 600;
      margin: 14px 0 6px;
      color: #334155;
    }}
    select, input[type="password"] {{
      width: 100%;
      box-sizing: border-box;
      padding: 12px 14px;
      font-size: 16px;
      border: 1px solid #cbd5e1;
      border-radius: 10px;
      background: #ffffff;
    }}
    button {{
      width: 100%;
      margin-top: 18px;
      padding: 13px 16px;
      font-size: 16px;
      font-weight: 700;
      color: #ffffff;
      background: #2563eb;
      border: none;
      border-radius: 10px;
      cursor: pointer;
    }}
    button:hover {{ background: #1d4ed8; }}
    .hint {{
      margin-top: 14px;
      font-size: 12px;
      color: #64748b;
      text-align: center;
    }}
    .badge {{
      display: inline-block;
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      margin-bottom: 12px;
    }}
    .badge-ok {{ background: #dcfce7; color: #166534; }}
    .badge-fail {{ background: #fee2e2; color: #991b1b; }}
    .retry {{
      display: inline-block;
      margin-top: 16px;
      color: #2563eb;
      font-weight: 600;
      text-decoration: none;
    }}
  </style>
</head>
<body>
  <main class="card">
    <div class="merchant">Hear It, Pick It, Book It</div>
    {body_html}
  </main>
</body>
</html>"""


@mcp.custom_route("/pay/{payment_intent_id}", methods=["GET"])
async def oob_payment_page(request):
    """Serve the Out-of-Band simulated payment checkout page (never exposes PINs or trip PII)."""
    from starlette.responses import HTMLResponse

    payment_intent_id = str(request.path_params.get("payment_intent_id", "")).strip()
    conn: aiosqlite.Connection | None = None
    try:
        conn = await _open_http_db()
        page_data = await _get_oob_payment_page_data(conn, payment_intent_id)
    except Exception:
        return HTMLResponse(
            _render_oob_html(
                "Payment Error",
                "<h1>Unable to load payment</h1><p class='meta'>Please return to your assistant and retry.</p>",
            ),
            status_code=500,
        )
    finally:
        if conn is not None:
            await conn.close()

    if page_data is None:
        return HTMLResponse(
            _render_oob_html(
                "Payment Not Found",
                "<h1>Payment intent not found</h1><p class='meta'>Check the payment link and try again.</p>",
            ),
            status_code=404,
        )

    safe_id = html.escape(page_data["payment_intent_id"])
    safe_title = html.escape(str(page_data["item_title"]))
    safe_dest = html.escape(str(page_data["destination"]))
    amount_str = html.escape(_format_oob_inr(int(page_data["amount_paise"])))

    if page_data["status"] == "SUCCEEDED":
        return HTMLResponse(
            _render_oob_html(
                "Payment Confirmed",
                f"""
                <span class="badge badge-ok">SUCCEEDED</span>
                <h1>Payment Confirmed — return to your assistant to finalize booking</h1>
                <div class="amount">{amount_str}</div>
                <p class="meta">{safe_title} ({safe_dest})<br/>Reference: {safe_id}</p>
                """,
            ),
            status_code=200,
        )

    body = f"""
    <h1>Complete Your Payment</h1>
    <div class="amount">{amount_str}</div>
    <p class="meta">{safe_title} ({safe_dest})<br/>Intent ID: {safe_id}</p>
    <form action="/pay/{safe_id}/submit" method="post">
      <label for="payment_method">Payment Method</label>
      <select name="payment_method" id="payment_method">
        <option value="UPI">UPI</option>
        <option value="CARD">Card</option>
      </select>
      <label for="pin">4-Digit UPI / Card PIN</label>
      <input type="password" id="pin" name="pin" inputmode="numeric" maxlength="4" minlength="4" pattern="[0-9]{{4}}" autocomplete="off" required placeholder="••••" />
      <button type="submit">Pay Now</button>
    </form>
    <p class="hint">Demo PIN: 1234 = Success, 0000 = Decline</p>
    """
    return HTMLResponse(_render_oob_html("Complete Payment", body), status_code=200)


@mcp.custom_route("/pay/{payment_intent_id}/submit", methods=["POST"])
async def oob_payment_submit(request):
    """Handle Out-of-Band PIN submission inside BEGIN IMMEDIATE without storing or logging PIN."""
    from starlette.responses import HTMLResponse

    payment_intent_id = str(request.path_params.get("payment_intent_id", "")).strip()
    try:
        form = await request.form()
        pin = str(form.get("pin", ""))
        payment_method = str(form.get("payment_method", "UPI"))
    except Exception:
        return HTMLResponse(
            _render_oob_html(
                "Invalid Request",
                "<h1>Payment Declined — please try again</h1><p class='meta'>Malformed checkout submission.</p>",
            ),
            status_code=400,
        )

    conn: aiosqlite.Connection | None = None
    try:
        conn = await _open_http_db()
        result = await _submit_oob_payment(
            conn,
            payment_intent_id=payment_intent_id,
            pin=pin,
            payment_method=payment_method,
        )
    except Exception:
        return HTMLResponse(
            _render_oob_html(
                "Payment Error",
                "<h1>Unable to process payment</h1><p class='meta'>Please return to your checkout page and retry.</p>",
            ),
            status_code=500,
        )
    finally:
        if conn is not None:
            await conn.close()

    if not result.get("found"):
        return HTMLResponse(
            _render_oob_html(
                "Payment Not Found",
                "<h1>Payment intent not found</h1><p class='meta'>Check the payment link and try again.</p>",
            ),
            status_code=404,
        )

    safe_id = html.escape(str(result["payment_intent_id"]))
    safe_method = html.escape(str(result.get("payment_method", "UPI")))
    amount_str = html.escape(_format_oob_inr(int(result["amount_paise"])))

    if result.get("status") == "SUCCEEDED":
        body = f"""
        <span class="badge badge-ok">SUCCEEDED</span>
        <h1>Payment Confirmed — return to your assistant to finalize booking</h1>
        <div class="amount">{amount_str}</div>
        <p class="meta">Method: {safe_method}<br/>Reference: {safe_id}</p>
        """
        return HTMLResponse(_render_oob_html("Payment Confirmed", body), status_code=200)

    reason = result.get("reason")
    reason_html = f"<br/>{html.escape(str(reason))}" if reason else ""
    body = f"""
    <span class="badge badge-fail">DECLINED</span>
    <h1>Payment Declined — please try again</h1>
    <div class="amount">{amount_str}</div>
    <p class="meta">Method: {safe_method}<br/>Reference: {safe_id}{reason_html}</p>
    <a class="retry" href="/pay/{safe_id}">Try Again</a>
    """
    return HTMLResponse(_render_oob_html("Payment Declined", body), status_code=200)


def create_http_app():
    """Build the ASGI app with /mcp (Streamable HTTP) and a zero-DB /health keep-alive route."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=transport_security,
    )

    async def health(request):
        return JSONResponse({"status": "ok", "service": "hear-it-pick-it-book-it"})

    app.router.routes.insert(0, Route("/health", health, methods=["GET"]))
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    port = int(os.getenv("PORT", os.getenv("MCP_PORT", "8765")))
    import uvicorn

    app = create_http_app()
    uvicorn.run(app, host="0.0.0.0", port=port)