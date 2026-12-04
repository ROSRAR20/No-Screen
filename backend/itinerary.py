"""Linked itinerary state, dependency checking, and two-step change previews."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

import aiosqlite
from pydantic import BaseModel, Field

from backend.db import begin_immediate
from backend.ledger import (
    BudgetExceededError,
    IdempotencyConflictError,
    LedgerError,
    StaleVersionError,
    _fetch_item,
    _fetch_trip,
    _utc_now,
    get_ledger_summary,
)


class ChangePreviewResult(BaseModel):
    preview_hash: str
    expected_version: int
    price_delta_paise: int
    change_fee_paise: int
    net_cash_impact_paise: int
    projected_available_paise: int
    affected_items: list[str] = Field(default_factory=list)
    spoken_summary: str


def _format_rupees(paise: int) -> str:
    sign = "-" if paise < 0 else ""
    abs_p = abs(paise)
    if abs_p % 100 == 0:
        return f"{sign}₹{abs_p // 100:,}"
    return f"{sign}₹{abs_p / 100:,.2f}"


def _compute_preview_hash(
    trip_id: str,
    item_id: str,
    itinerary_version: int,
    start_iso: str,
    end_iso: str,
    price_paise: int,
    change_fee_paise: int,
) -> str:
    payload = (
        f"{trip_id}|{item_id}|{itinerary_version}|"
        f"{start_iso}|{end_iso}|{price_paise}|{change_fee_paise}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _fetch_active_other_items(
    db: aiosqlite.Connection, trip_id: str, exclude_item_id: str
) -> list[dict[str, Any]]:
    async with db.execute(
        "SELECT item_id, trip_id, category, title, status, price_paise, "
        "cancel_fee_bps, start_iso, end_iso, pnr, hold_expires_at, metadata_json "
        "FROM itinerary_items "
        "WHERE trip_id = ? AND item_id != ? AND status IN ('HELD', 'CONFIRMED', 'MODIFIED')",
        (trip_id, exclude_item_id),
    ) as cursor:
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


def _detect_flight_shift_impacts(
    old_start: datetime,
    old_end: datetime,
    new_start: datetime,
    new_end: datetime,
    other_items: list[dict[str, Any]],
) -> list[str]:
    warnings: list[str] = []
    other_flights = [o for o in other_items if o["category"] in ("FLIGHT", "TRAIN", "BUS")]

    # Determine outbound arrival and return departure bounds
    if other_flights:
        all_flight_windows = sorted(
            [(new_start, new_end)]
            + [(datetime.fromisoformat(f["start_iso"]), datetime.fromisoformat(f["end_iso"])) for f in other_flights],
            key=lambda w: w[0],
        )
        outbound_arrival = all_flight_windows[0][1]
        return_departure = all_flight_windows[-1][0]
        window_start = all_flight_windows[0][0]
        window_end = all_flight_windows[-1][1]
    elif (new_end - new_start) > timedelta(hours=12):
        # Single transit item representing the full trip window
        window_start = new_start
        window_end = new_end
        outbound_arrival = new_start
        return_departure = new_end
    else:
        # Single transit leg (assumed outbound)
        window_start = new_start
        window_end = None
        outbound_arrival = new_end
        return_departure = None

    for other in other_items:
        o_start = datetime.fromisoformat(other["start_iso"])
        o_end = datetime.fromisoformat(other["end_iso"])
        if other["category"] == "HOTEL":
            if o_start < window_start or (window_end is not None and o_end > window_end):
                warnings.append(
                    f"hotel_window_mismatch: {other['item_id']} ({other['title']}) falls outside new flight window"
                )
        elif other["category"] == "ACTIVITY":
            earliest_ok = outbound_arrival + timedelta(minutes=90)
            latest_ok = (return_departure - timedelta(minutes=150)) if return_departure else None
            if o_start < earliest_ok or (latest_ok is not None and o_end > latest_ok):
                warnings.append(
                    f"activity_buffer_violation: {other['item_id']} ({other['title']}) falls outside safe flight buffer"
                )
        elif other["category"] == "TRANSFER" and new_end != old_end:
            warnings.append(
                f"transfer_pickup_adjustment: {other['item_id']} ({other['title']}) needs a pickup time adjustment"
            )

    # Check activity-vs-activity overlaps
    activities = [o for o in other_items if o["category"] == "ACTIVITY"]
    for i, act_a in enumerate(activities):
        a_start = datetime.fromisoformat(act_a["start_iso"])
        a_end = datetime.fromisoformat(act_a["end_iso"])
        for act_b in activities[i + 1 :]:
            b_start = datetime.fromisoformat(act_b["start_iso"])
            b_end = datetime.fromisoformat(act_b["end_iso"])
            if a_start < b_end and a_end > b_start:
                warnings.append(
                    f"activity_overlap: {act_a['item_id']} overlaps {act_b['item_id']}"
                )

    return warnings


def _detect_hotel_shorten_impacts(
    old_start: datetime,
    old_end: datetime,
    new_start: datetime,
    new_end: datetime,
    other_items: list[dict[str, Any]],
) -> list[str]:
    warnings: list[str] = []
    if new_end < old_end or new_start > old_start:
        for other in other_items:
            if other["category"] == "ACTIVITY":
                a_start = datetime.fromisoformat(other["start_iso"])
                a_end = datetime.fromisoformat(other["end_iso"])
                if a_start < new_start or a_end > new_end:
                    warnings.append(
                        f"orphaned_dependency: {other['item_id']} ({other['title']}) scheduled on dropped night"
                    )
    return warnings


async def preview_itinerary_change(
    db: aiosqlite.Connection,
    trip_id: str,
    item_id: str,
    new_option_id: str | None = None,
    new_start_iso: str | None = None,
    new_end_iso: str | None = None,
    new_price_paise: int | None = None,
    change_fee_bps: int | None = None,
) -> ChangePreviewResult:
    """Pure read-only simulation of modifying a CONFIRMED/MODIFIED item."""
    trip = await _fetch_trip(db, trip_id)
    item = await _fetch_item(db, trip_id, item_id)
    if item["status"] not in ("CONFIRMED", "MODIFIED"):
        raise LedgerError(f"Cannot modify item {item_id} with status {item['status']}")

    eff_start_iso = new_start_iso if new_start_iso is not None else item["start_iso"]
    eff_end_iso = new_end_iso if new_end_iso is not None else item["end_iso"]
    eff_price_paise = int(new_price_paise) if new_price_paise is not None else int(item["price_paise"])
    fee_bps = int(change_fee_bps) if change_fee_bps is not None else int(item["cancel_fee_bps"])

    old_price_paise = int(item["price_paise"])
    price_delta_paise = eff_price_paise - old_price_paise
    change_fee_paise = (old_price_paise * fee_bps + 5000) // 10000
    net_cash_impact_paise = price_delta_paise + change_fee_paise

    summary = await get_ledger_summary(db, trip_id)
    available_paise = int(summary["available_paise"])
    projected_available_paise = available_paise - net_cash_impact_paise
    if projected_available_paise < 0:
        shortfall = -projected_available_paise
        raise BudgetExceededError(
            f"Change requires {_format_rupees(net_cash_impact_paise)} "
            f"(shortfall of {_format_rupees(shortfall)})",
            shortfall_paise=shortfall,
        )

    other_items = await _fetch_active_other_items(db, trip_id, item_id)
    new_start_dt = datetime.fromisoformat(eff_start_iso)
    new_end_dt = datetime.fromisoformat(eff_end_iso)

    affected_items: list[str] = []
    old_start_dt = datetime.fromisoformat(item["start_iso"])
    old_end_dt = datetime.fromisoformat(item["end_iso"])
    if item["category"] in ("FLIGHT", "TRAIN", "BUS"):
        affected_items.extend(
            _detect_flight_shift_impacts(old_start_dt, old_end_dt, new_start_dt, new_end_dt, other_items)
        )
    elif item["category"] == "HOTEL":
        affected_items.extend(
            _detect_hotel_shorten_impacts(old_start_dt, old_end_dt, new_start_dt, new_end_dt, other_items)
        )

    preview_hash = _compute_preview_hash(
        trip_id=trip_id,
        item_id=item_id,
        itinerary_version=int(trip["itinerary_version"]),
        start_iso=eff_start_iso,
        end_iso=eff_end_iso,
        price_paise=eff_price_paise,
        change_fee_paise=change_fee_paise,
    )

    if net_cash_impact_paise >= 0:
        impact_text = f"costs {_format_rupees(net_cash_impact_paise)} extra"
    else:
        impact_text = f"refunds {_format_rupees(-net_cash_impact_paise)}"

    warn_text = f" {len(affected_items)} warning(s)." if affected_items else ""
    spoken = (
        f"Change to {item['title']} {impact_text} "
        f"(fee {_format_rupees(change_fee_paise)}), leaving {_format_rupees(projected_available_paise)}.{warn_text}"
    )
    words = spoken.split()
    if len(words) >= 35:
        spoken = " ".join(words[:34])

    return ChangePreviewResult(
        preview_hash=preview_hash,
        expected_version=int(trip["itinerary_version"]),
        price_delta_paise=price_delta_paise,
        change_fee_paise=change_fee_paise,
        net_cash_impact_paise=net_cash_impact_paise,
        projected_available_paise=projected_available_paise,
        affected_items=affected_items,
        spoken_summary=spoken,
    )


async def apply_itinerary_change(
    db: aiosqlite.Connection,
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
    """Atomically apply a previewed itinerary change and post ledger deltas."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LedgerError("idempotency_key must be a non-empty string")
    now_iso = _utc_now().isoformat()

    async with begin_immediate(db):
        change_keys = (
            f"{idempotency_key}:MODIFY_DEBIT",
            f"{idempotency_key}:MODIFY_REFUND",
            f"{idempotency_key}:CANCEL_FEE",
        )
        async with db.execute(
            "SELECT trip_id, item_id FROM ledger_entries WHERE idempotency_key IN (?, ?, ?)",
            change_keys,
        ) as cur:
            existing_rows = await cur.fetchall()

        if existing_rows:
            for row in existing_rows:
                if row["trip_id"] != trip_id or row["item_id"] != item_id:
                    raise IdempotencyConflictError(
                        "Idempotency key reused for a different trip or item"
                    )
        else:
            trip = await _fetch_trip(db, trip_id)
            if int(trip["itinerary_version"]) != expected_version:
                raise StaleVersionError(
                    f"Expected version {expected_version}, current is {trip['itinerary_version']}"
                )

            item = await _fetch_item(db, trip_id, item_id)
            if item["status"] not in ("CONFIRMED", "MODIFIED"):
                raise LedgerError(f"Cannot modify item {item_id} with status {item['status']}")

            eff_start_iso = new_start_iso if new_start_iso is not None else item["start_iso"]
            eff_end_iso = new_end_iso if new_end_iso is not None else item["end_iso"]
            eff_price_paise = int(new_price_paise) if new_price_paise is not None else int(item["price_paise"])
            eff_title = new_title if new_title is not None else item["title"]
            fee_bps = int(change_fee_bps) if change_fee_bps is not None else int(item["cancel_fee_bps"])

            old_price_paise = int(item["price_paise"])
            price_delta_paise = eff_price_paise - old_price_paise
            change_fee_paise = (old_price_paise * fee_bps + 5000) // 10000
            net_cash_impact_paise = price_delta_paise + change_fee_paise

            expected_hash = _compute_preview_hash(
                trip_id=trip_id,
                item_id=item_id,
                itinerary_version=int(trip["itinerary_version"]),
                start_iso=eff_start_iso,
                end_iso=eff_end_iso,
                price_paise=eff_price_paise,
                change_fee_paise=change_fee_paise,
            )
            if expected_hash != preview_hash:
                raise StaleVersionError("preview_hash does not match current itinerary state")

            summary = await get_ledger_summary(db, trip_id)
            if int(summary["available_paise"]) - net_cash_impact_paise < 0:
                shortfall = net_cash_impact_paise - int(summary["available_paise"])
                raise BudgetExceededError(
                    f"Insufficient budget for change (shortfall {shortfall} paise)",
                    shortfall_paise=shortfall,
                )

            if price_delta_paise > 0:
                await db.execute(
                    "INSERT INTO ledger_entries "
                    "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                    "VALUES (?, ?, ?, 'MODIFY_DEBIT', ?, ?, ?)",
                    (
                        trip_id,
                        item_id,
                        f"{idempotency_key}:MODIFY_DEBIT",
                        price_delta_paise,
                        f"Modify debit for {item_id}",
                        now_iso,
                    ),
                )
            elif price_delta_paise < 0:
                await db.execute(
                    "INSERT INTO ledger_entries "
                    "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                    "VALUES (?, ?, ?, 'MODIFY_REFUND', ?, ?, ?)",
                    (
                        trip_id,
                        item_id,
                        f"{idempotency_key}:MODIFY_REFUND",
                        -price_delta_paise,
                        f"Modify refund for {item_id}",
                        now_iso,
                    ),
                )

            if change_fee_paise > 0:
                await db.execute(
                    "INSERT INTO ledger_entries "
                    "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                    "VALUES (?, ?, ?, 'CANCEL_FEE', ?, ?, ?)",
                    (
                        trip_id,
                        item_id,
                        f"{idempotency_key}:CANCEL_FEE",
                        change_fee_paise,
                        f"Modify change fee for {item_id}",
                        now_iso,
                    ),
                )

            await db.execute(
                "UPDATE itinerary_items "
                "SET status = 'MODIFIED', start_iso = ?, end_iso = ?, price_paise = ?, title = ? "
                "WHERE item_id = ? AND trip_id = ?",
                (eff_start_iso, eff_end_iso, eff_price_paise, eff_title, item_id, trip_id),
            )
            await db.execute(
                "UPDATE trips SET itinerary_version = itinerary_version + 1 WHERE trip_id = ?",
                (trip_id,),
            )

    item = await _fetch_item(db, trip_id, item_id)
    trip = await _fetch_trip(db, trip_id)
    summary = await get_ledger_summary(db, trip_id)
    return {"item": item, "itinerary_version": trip["itinerary_version"], "ledger": summary}


async def get_itinerary_and_ledger(db: aiosqlite.Connection, trip_id: str) -> dict[str, Any]:
    """Read back full itinerary items, ledger summary, rejection notes, and itinerary_version."""
    trip = await _fetch_trip(db, trip_id)
    async with db.execute(
        "SELECT item_id, trip_id, category, title, status, price_paise, "
        "cancel_fee_bps, start_iso, end_iso, pnr, hold_expires_at, metadata_json "
        "FROM itinerary_items WHERE trip_id = ? ORDER BY start_iso ASC, item_id ASC",
        (trip_id,),
    ) as cur:
        items = [dict(r) for r in await cur.fetchall()]

    async with db.execute(
        "SELECT note_id, trip_id, category, constraint_type, field, operator, "
        "value_json, raw_quote, created_at FROM rejection_notes "
        "WHERE trip_id = ? ORDER BY note_id ASC",
        (trip_id,),
    ) as cur:
        notes = [dict(r) for r in await cur.fetchall()]

    summary = await get_ledger_summary(db, trip_id)
    return {
        "trip_id": trip_id,
        "destination": trip["destination"],
        "itinerary_version": trip["itinerary_version"],
        "items": items,
        "ledger": summary,
        "rejection_notes": notes,
    }
