"""Group fairness, personal budget dealbreakers, and Hamilton split engine."""

from __future__ import annotations

from difflib import SequenceMatcher
import hashlib
import json
from typing import Any

import aiosqlite
from pydantic import BaseModel, Field

from backend.db import begin_immediate
from backend.ledger import (
    LedgerError,
    _fetch_trip,
    format_rupees_decimal,
    get_ledger_summary,
    hamilton_split,
)


class TravelerSplit(BaseModel):
    traveler_id: str
    name: str
    email: str
    split_weight: int
    owed_paise: int
    owed_rupees: str = "0.00"
    max_personal_budget_paise: int | None = None
    over_personal_cap: bool = False
    breakdown: list[dict[str, Any]] = Field(default_factory=list)


class GroupSplitResult(BaseModel):
    trip_id: str
    total_reconciled_paise: int
    total_reconciled_rupees: str = "0.00"
    travelers: list[TravelerSplit] = Field(default_factory=list)


def _format_rupees(paise: int) -> str:
    if paise % 100 == 0:
        return f"₹{paise // 100:,}"
    return f"₹{paise / 100:,.2f}"


async def _fetch_travelers(db: aiosqlite.Connection, trip_id: str) -> list[dict[str, Any]]:
    async with db.execute(
        "SELECT traveler_id, trip_id, name, email, split_weight, "
        "max_personal_budget_paise, preferences_json "
        "FROM travelers WHERE trip_id = ? ORDER BY traveler_id ASC",
        (trip_id,),
    ) as cur:
        rows = await cur.fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["preferences"] = json.loads(item["preferences_json"] or "{}")
        result.append(item)
    return result


async def add_travelers(
    db: aiosqlite.Connection,
    trip_id: str,
    travelers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Insert or update travelers for a trip and return all persisted travelers."""
    await _fetch_trip(db, trip_id)
    if not isinstance(travelers, list) or not travelers:
        raise LedgerError("travelers must be a non-empty list of traveler dicts")

    async with begin_immediate(db):
        async with db.execute(
            "SELECT traveler_id, name FROM travelers WHERE trip_id = ?",
            (trip_id,),
        ) as cur:
            existing_rows = await cur.fetchall()
        existing_by_name = {
            str(r["name"]).strip().lower(): str(r["traveler_id"])
            for r in existing_rows
            if r["name"]
        }

        for idx, t in enumerate(travelers, start=1):
            if not isinstance(t, dict):
                raise LedgerError("Each traveler entry must be a dictionary")
            name = str(t.get("name") or "").strip()
            if not name:
                raise LedgerError("Each traveler must include a non-empty 'name'")

            raw_tid = t.get("traveler_id") if t.get("traveler_id") is not None else t.get("id")
            if raw_tid is not None and str(raw_tid).strip():
                tid = str(raw_tid).strip()
            elif name.lower() in existing_by_name:
                tid = existing_by_name[name.lower()]
            else:
                digest = hashlib.sha256(f"{trip_id}:{idx}:{name.lower()}".encode("utf-8")).hexdigest()[:10]
                tid = f"trav-{digest}"
                existing_by_name[name.lower()] = tid

            email = str(t.get("email") or "").strip()
            weight_raw = t.get("split_weight")
            try:
                weight = 1 if weight_raw is None or weight_raw == "" else int(weight_raw)
            except (TypeError, ValueError) as exc:
                raise LedgerError(f"split_weight must be a positive integer for traveler {name}") from exc
            if weight <= 0:
                raise LedgerError(f"split_weight must be positive for traveler {tid}")

            max_cap = None
            for cap_key in (
                "max_personal_budget_paise",
                "personal_budget_cap_paise",
                "cap_paise",
                "personal_budget_paise",
                "budget_cap_paise",
                "max_budget_paise",
            ):
                if t.get(cap_key) is not None and t.get(cap_key) != "":
                    max_cap = t.get(cap_key)
                    break
            if max_cap is not None:
                try:
                    max_cap_val: int | None = int(max_cap)
                except (TypeError, ValueError) as exc:
                    raise LedgerError(
                        f"max_personal_budget_paise must be an integer in paise for traveler {name}"
                    ) from exc
                if max_cap_val < 0:
                    raise LedgerError(
                        f"max_personal_budget_paise must be non-negative for traveler {name}"
                    )
            else:
                max_cap_val = None

            prefs = t.get("preferences")
            if prefs is None:
                raw_prefs = t.get("preferences_json")
                if raw_prefs is None or raw_prefs == "":
                    prefs_json = "{}"
                elif isinstance(raw_prefs, str):
                    prefs_json = raw_prefs
                else:
                    prefs_json = json.dumps(raw_prefs)
            else:
                prefs_json = prefs if isinstance(prefs, str) else json.dumps(prefs)

            async with db.execute(
                "SELECT trip_id FROM travelers WHERE traveler_id = ?",
                (tid,),
            ) as cur:
                existing_traveler = await cur.fetchone()
            if existing_traveler is not None and existing_traveler["trip_id"] != trip_id:
                raise LedgerError(
                    "traveler_id is already associated with another trip; choose a distinct traveler_id."
                )

            await db.execute(
                """
                INSERT INTO travelers (
                    traveler_id, trip_id, name, email, split_weight,
                    max_personal_budget_paise, preferences_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(traveler_id) DO UPDATE SET
                    name = excluded.name,
                    email = CASE
                        WHEN excluded.email = '' THEN travelers.email
                        ELSE excluded.email
                    END,
                    split_weight = excluded.split_weight,
                    max_personal_budget_paise = COALESCE(
                        excluded.max_personal_budget_paise,
                        travelers.max_personal_budget_paise
                    ),
                    preferences_json = CASE
                        WHEN excluded.preferences_json = '{}' THEN travelers.preferences_json
                        ELSE excluded.preferences_json
                    END
                WHERE travelers.trip_id = excluded.trip_id
                """,
                (tid, trip_id, name, email, weight, max_cap_val, prefs_json),
            )

    return await _fetch_travelers(db, trip_id)


def _match_traveler_by_name(query: str, travelers: list[dict[str, Any]]) -> str | None:
    q = query.strip().lower()
    if not q:
        return None

    # 1. Exact match on name or traveler_id
    for t in travelers:
        if t["name"].strip().lower() == q or t["traveler_id"].strip().lower() == q:
            return t["traveler_id"]

    # 2. Word / substring match (e.g. "alden" matches "Alden Ross")
    for t in travelers:
        name_l = t["name"].strip().lower()
        if q in name_l.split() or q in name_l:
            return t["traveler_id"]

    # 3. Fuzzy match via SequenceMatcher
    best_id: str | None = None
    best_ratio = 0.0
    for t in travelers:
        name_l = t["name"].strip().lower()
        ratio = max(
            SequenceMatcher(None, q, name_l).ratio(),
            *(SequenceMatcher(None, q, part).ratio() for part in name_l.split()),
        )
        if ratio > best_ratio:
            best_ratio = ratio
            best_id = t["traveler_id"]
    if best_ratio >= 0.75:
        return best_id
    return None


async def set_item_participants(
    db: aiosqlite.Connection,
    item_id: str,
    traveler_ids: list[str] | None = None,
    exclude_traveler_names: list[str] | None = None,
) -> list[str]:
    """Replace item_participants for an item via traveler_ids or exclude_traveler_names."""
    if not isinstance(item_id, str) or not item_id.strip():
        raise LedgerError("item_id must be a non-empty string")

    async with begin_immediate(db):
        async with db.execute(
            "SELECT trip_id FROM itinerary_items WHERE item_id = ?",
            (item_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise LedgerError(f"Item not found: {item_id}")

        trip_id = row["trip_id"]
        trip_travelers = await _fetch_travelers(db, trip_id)
        valid_traveler_ids = {t["traveler_id"] for t in trip_travelers}

        if traveler_ids is not None:
            deduped = list(dict.fromkeys(str(tid) for tid in traveler_ids))
            invalid_ids = [tid for tid in deduped if tid not in valid_traveler_ids]
            if invalid_ids:
                raise LedgerError(
                    f"Traveler ID(s) do not belong to trip {trip_id}: {', '.join(invalid_ids)}"
                )
        elif exclude_traveler_names:
            excluded_ids: set[str] = set()
            for raw_name in exclude_traveler_names:
                matched_id = _match_traveler_by_name(str(raw_name), trip_travelers)
                if matched_id is None:
                    raise LedgerError(
                        f"Traveler {raw_name!r} not found on trip {trip_id}"
                    )
                excluded_ids.add(matched_id)
            deduped = [
                t["traveler_id"]
                for t in trip_travelers
                if t["traveler_id"] not in excluded_ids
            ]
            if not deduped:
                raise LedgerError("Cannot exclude all travelers from an item")
        else:
            deduped = [t["traveler_id"] for t in trip_travelers]

        await db.execute("DELETE FROM item_participants WHERE item_id = ?", (item_id,))
        for tid in deduped:
            await db.execute(
                "INSERT INTO item_participants (item_id, traveler_id) VALUES (?, ?)",
                (item_id, tid),
            )

    async with db.execute(
        "SELECT traveler_id FROM item_participants WHERE item_id = ? ORDER BY traveler_id ASC",
        (item_id,),
    ) as cur:
        return [r["traveler_id"] for r in await cur.fetchall()]


async def compute_group_split(
    db: aiosqlite.Connection,
    trip_id: str,
    redistribute_cap_overflow: bool = False,
) -> GroupSplitResult:
    """Compute exact per-traveler Hamilton splits matching net_committed_paise."""
    await _fetch_trip(db, trip_id)
    summary = await get_ledger_summary(db, trip_id)
    net_committed_paise = int(summary["net_committed_paise"])

    travelers = await _fetch_travelers(db, trip_id)
    if not travelers:
        return GroupSplitResult(
            trip_id=trip_id,
            total_reconciled_paise=0,
            travelers=[],
        )

    travelers_by_id = {t["traveler_id"]: t for t in travelers}
    owed_map: dict[str, int] = {t["traveler_id"]: 0 for t in travelers}
    breakdowns: dict[str, list[dict[str, Any]]] = {t["traveler_id"]: [] for t in travelers}

    async with db.execute(
        "SELECT item_id, title, status, price_paise FROM itinerary_items "
        "WHERE trip_id = ? ORDER BY start_iso ASC, item_id ASC",
        (trip_id,),
    ) as cur:
        items = [dict(r) for r in await cur.fetchall()]
    items_by_id = {i["item_id"]: i for i in items}

    async with db.execute(
        "SELECT ip.item_id, ip.traveler_id "
        "FROM item_participants ip "
        "JOIN itinerary_items ii ON ii.item_id = ip.item_id "
        "WHERE ii.trip_id = ?",
        (trip_id,),
    ) as cur:
        part_rows = await cur.fetchall()

    participants_by_item: dict[str, list[str]] = {}
    for row in part_rows:
        participants_by_item.setdefault(row["item_id"], []).append(row["traveler_id"])

    def _weights_for_item(item_id: str) -> dict[str, int]:
        tids = [tid for tid in participants_by_item.get(item_id, []) if tid in travelers_by_id]
        if not tids:
            tids = list(travelers_by_id.keys())
        return {tid: int(travelers_by_id[tid]["split_weight"]) for tid in tids}

    # 1. Split active (CONFIRMED/MODIFIED) item prices
    for item in items:
        if item["status"] in ("CONFIRMED", "MODIFIED") and int(item["price_paise"]) > 0:
            weights = _weights_for_item(item["item_id"])
            shares = hamilton_split(int(item["price_paise"]), weights)
            for tid, share in shares.items():
                owed_map[tid] += share
                breakdowns[tid].append(
                    {
                        "item_id": item["item_id"],
                        "title": item["title"],
                        "charge_type": "BOOKING",
                        "share_paise": share,
                    }
                )

    # 2. Split any CANCEL_FEE ledger entries across that item's participants
    async with db.execute(
        "SELECT item_id, amount_paise FROM ledger_entries "
        "WHERE trip_id = ? AND entry_type = 'CANCEL_FEE' ORDER BY entry_id ASC",
        (trip_id,),
    ) as cur:
        fee_rows = await cur.fetchall()

    for row in fee_rows:
        fee_amt = int(row["amount_paise"])
        if fee_amt <= 0:
            continue
        iid = row["item_id"]
        if iid and iid in items_by_id:
            weights = _weights_for_item(iid)
            title = items_by_id[iid]["title"]
        else:
            weights = {t["traveler_id"]: int(t["split_weight"]) for t in travelers}
            title = "Trip fee"
        shares = hamilton_split(fee_amt, weights)
        for tid, share in shares.items():
            owed_map[tid] += share
            breakdowns[tid].append(
                {
                    "item_id": iid,
                    "title": title,
                    "charge_type": "CANCEL_FEE",
                    "share_paise": share,
                }
            )

    total_reconciled = sum(owed_map.values())
    assert total_reconciled == net_committed_paise, (
        f"Group split {total_reconciled} != net_committed_paise {net_committed_paise}"
    )

    if redistribute_cap_overflow:
        if all(t["max_personal_budget_paise"] is not None for t in travelers):
            total_caps = sum(int(t["max_personal_budget_paise"]) for t in travelers)
            if total_reconciled > total_caps:
                raise LedgerError(
                    f"Total committed {format_rupees_decimal(total_reconciled)} rupees exceeds "
                    f"sum of all travelers' personal caps ({format_rupees_decimal(total_caps)} rupees)."
                )

        locked: set[str] = set()
        while True:
            over_cap = [
                t
                for t in travelers
                if t["traveler_id"] not in locked
                and t["max_personal_budget_paise"] is not None
                and owed_map[t["traveler_id"]] > int(t["max_personal_budget_paise"])
            ]
            if not over_cap:
                break

            excess_paise = 0
            for t in over_cap:
                tid = t["traveler_id"]
                cap_val = int(t["max_personal_budget_paise"])
                delta = owed_map[tid] - cap_val
                excess_paise += delta
                owed_map[tid] = cap_val
                locked.add(tid)
                breakdowns[tid].append(
                    {
                        "item_id": None,
                        "title": "Personal cap overflow redistributed",
                        "charge_type": "CAP_REDISTRIBUTION",
                        "share_paise": -delta,
                    }
                )

            unlocked = [t for t in travelers if t["traveler_id"] not in locked]
            if not unlocked:
                raise LedgerError(
                    "All travelers hit their personal budget caps; cannot redistribute excess."
                )

            redist_weights = {t["traveler_id"]: int(t["split_weight"]) for t in unlocked}
            extra_shares = hamilton_split(excess_paise, redist_weights)
            for tid, add_amt in extra_shares.items():
                owed_map[tid] += add_amt
                breakdowns[tid].append(
                    {
                        "item_id": None,
                        "title": "Absorbed cap overflow",
                        "charge_type": "CAP_REDISTRIBUTION",
                        "share_paise": add_amt,
                    }
                )

        total_reconciled = sum(owed_map.values())
        assert total_reconciled == net_committed_paise, (
            f"Redistributed split {total_reconciled} != net_committed_paise {net_committed_paise}"
        )

    split_list = [
        TravelerSplit(
            traveler_id=t["traveler_id"],
            name=t["name"],
            email=t["email"],
            split_weight=int(t["split_weight"]),
            owed_paise=owed_map[t["traveler_id"]],
            owed_rupees=format_rupees_decimal(owed_map[t["traveler_id"]]),
            max_personal_budget_paise=t["max_personal_budget_paise"],
            over_personal_cap=(
                t["max_personal_budget_paise"] is not None
                and owed_map[t["traveler_id"]] > int(t["max_personal_budget_paise"])
            ),
            breakdown=breakdowns[t["traveler_id"]],
        )
        for t in travelers
    ]

    return GroupSplitResult(
        trip_id=trip_id,
        total_reconciled_paise=total_reconciled,
        total_reconciled_rupees=format_rupees_decimal(total_reconciled),
        travelers=split_list,
    )


def _option_total_paise(opt: dict[str, Any], nights: int, traveler_count: int) -> int:
    if "total_price_paise" in opt:
        return int(opt["total_price_paise"])
    if "_total_price_paise" in opt:
        return int(opt["_total_price_paise"])
    cat = str(opt.get("category", "")).upper()
    if cat == "HOTEL" or "price_per_night_paise" in opt:
        return int(opt["price_per_night_paise"]) * max(1, nights)
    if cat == "TRANSFER":
        return int(opt["price_paise"])
    return int(opt["price_paise"]) * max(1, traveler_count)


def _violates_traveler_preferences(
    opt: dict[str, Any], traveler: dict[str, Any]
) -> str | None:
    prefs: dict[str, Any] = traveler.get("preferences") or {}
    amenities = set(opt.get("amenities") or [])

    req_amenities = prefs.get("required_amenities", [])
    if isinstance(req_amenities, str):
        req_amenities = [req_amenities]
    for req in req_amenities:
        if "amenities" in opt and req not in amenities:
            return f"{traveler['name']} requires {req}"

    for key in ("veg_breakfast", "quiet_zone", "pool", "wifi", "free_cancellation"):
        if prefs.get(key) is True and "amenities" in opt and key not in amenities:
            return f"{traveler['name']} requires {key}"

    excluded_types = prefs.get("excluded_property_types", [])
    if opt.get("property_type") and opt["property_type"] in excluded_types:
        return f"{traveler['name']} excluded {opt['property_type']}"

    if prefs.get("no_hostels") is True and opt.get("property_type") == "hostel":
        return f"{traveler['name']} excluded hostel"

    min_rating = prefs.get("min_rating")
    if min_rating is not None and "rating" in opt and float(opt["rating"]) < float(min_rating):
        return f"{traveler['name']} requires rating >= {min_rating}"

    return None


async def filter_group_dealbreakers(
    db: aiosqlite.Connection,
    trip_id: str,
    candidate_options: list[dict[str, Any]],
    nights: int = 1,
    travelers_count: int | None = None,
) -> dict[str, Any]:
    """Enforce Average Without Misery: drop options violating any traveler's cap or hard preference."""
    await _fetch_trip(db, trip_id)
    travelers = await _fetch_travelers(db, trip_id)
    if not travelers:
        return {
            "options": list(candidate_options),
            "dropped_count": 0,
            "dropped_reasons": [],
            "group_fairness_note": "No group constraints configured.",
        }

    weights = {t["traveler_id"]: int(t["split_weight"]) for t in travelers}
    eff_count = travelers_count if travelers_count is not None else len(travelers)

    surviving: list[dict[str, Any]] = []
    dropped_reasons: list[str] = []

    for opt in candidate_options:
        total_paise = _option_total_paise(opt, nights=nights, traveler_count=eff_count)
        shares = hamilton_split(total_paise, weights)
        label = opt.get("title") or opt.get("option_id") or "option"
        blocker: str | None = None

        for t in travelers:
            tid = t["traveler_id"]
            cap = t["max_personal_budget_paise"]
            if cap is not None and shares[tid] > int(cap):
                blocker = (
                    f"{label} dropped: {t['name']}'s share {_format_rupees(shares[tid])} "
                    f"exceeds personal cap {_format_rupees(int(cap))}"
                )
                break
            pref_reason = _violates_traveler_preferences(opt, t)
            if pref_reason:
                blocker = f"{label} dropped: {pref_reason}"
                break

        if blocker:
            dropped_reasons.append(blocker)
        else:
            surviving.append(opt)

    dropped_count = len(candidate_options) - len(surviving)
    if dropped_count == 0:
        note = f"All {len(surviving)} options satisfy every traveler's budget cap and preferences."
    else:
        note = (
            f"Dropped {dropped_count} option(s) for group fairness: "
            + "; ".join(dropped_reasons)
        )

    return {
        "options": surviving,
        "dropped_count": dropped_count,
        "dropped_reasons": dropped_reasons,
        "group_fairness_note": note,
    }
