"""Rule-of-Three decision engine and persistent rejection notes."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import aiosqlite
from pydantic import BaseModel, Field

from backend.catalog import (
    alternative_modes_for_window,
    classify_time_window,
    distance_to_time_window_hours,
    get_catalog_options,
    normalize_category,
    normalize_time_window,
)
from backend.db import begin_immediate
from backend.ledger import _fetch_trip, format_rupees_decimal, get_category_budgets, get_ledger_summary

logger = logging.getLogger("hipb.decision")

SUPPORTED_OPERATORS = ("gt", "gte", "lt", "lte", "eq", "neq", "not_in", "contains")
SUPPORTED_CONSTRAINT_TYPES = ("hard_filter", "soft_penalty")


class NoFeasibleOptionsError(Exception):
    """Raised when zero catalog options survive budget, rejection notes, and overlap filters."""

    def __init__(
        self,
        message: str,
        screened_count: int = 0,
        dropped_reasons: list[str] | None = None,
        shortfall_paise: int | None = None,
    ) -> None:
        super().__init__(message)
        self.screened_count = screened_count
        self.dropped_reasons = dropped_reasons or []
        self.shortfall_paise = shortfall_paise


class RankedOption(BaseModel):
    archetype: Literal["best_value", "balanced", "convenience"]
    option_id: str
    title: str
    total_price_paise: int
    total_price_rupees: str
    cancel_fee_bps: int
    tradeoff_vs_cheapest: str
    spoken_summary: str
    time_window: str | None = None
    within_budget: bool = True
    budget_shortfall_paise: int = 0


class RuleOfThreeResult(BaseModel):
    options: list[RankedOption] = Field(default_factory=list, max_length=3)
    screened_count: int
    dropped_summary: list[str] = Field(default_factory=list)
    honored_rejection_notes: list[str] = Field(default_factory=list)
    exact_time_match: bool = True
    fallback_reason: str | None = None
    alternative_modes_in_window: list[str] = Field(default_factory=list)
    budget_exceeded: bool = False
    budget_warning: str | None = None


def _format_rupees(paise: int) -> str:
    if paise % 100 == 0:
        return f"₹{paise // 100:,}"
    return f"₹{paise / 100:,.2f}"


def _matches_locality_or_zone(item: dict[str, Any], target: Any, operator: str) -> bool:
    loc = str(item.get("locality", "")).strip().lower()
    zone = str(item.get("zone", "")).strip().lower()
    if isinstance(target, (list, tuple, set)):
        targets = {str(t).strip().lower() for t in target}
        if operator == "not_in":
            return loc not in targets and zone not in targets
        return loc in targets or zone in targets

    tgt = str(target).strip().lower()
    matched = (loc == tgt) or (zone == tgt)
    if operator == "eq":
        return matched
    if operator == "neq":
        return not matched
    if operator == "contains":
        return tgt in loc or tgt in zone
    return matched


def _matches_constraint(item: dict[str, Any], field: str, operator: str, target: Any) -> bool:
    """Return True if item satisfies the constraint (i.e. passes hard_filter / avoids soft_penalty)."""
    if field in ("locality", "zone") and ("locality" in item or "zone" in item):
        if operator in ("eq", "neq", "not_in", "contains"):
            return _matches_locality_or_zone(item, target, operator)
    if field not in item:
        return True
    val = item[field]
    if operator == "gt":
        return val > target
    if operator == "gte":
        return val >= target
    if operator == "lt":
        return val < target
    if operator == "lte":
        return val <= target
    if operator == "eq":
        return val == target
    if operator == "neq":
        return val != target
    if operator == "not_in":
        return val not in target
    if operator == "contains":
        if isinstance(val, (list, tuple, set, str)):
            return target in val
        return False
    raise ValueError(f"Unsupported operator: {operator}")


async def record_rejection_note(
    db: aiosqlite.Connection,
    trip_id: str,
    category: str,
    constraint_type: str,
    field: str,
    operator: str,
    value: Any,
    raw_quote: str,
) -> dict[str, Any]:
    """Persist a user preference/rejection constraint into rejection_notes."""
    await _fetch_trip(db, trip_id)
    if constraint_type not in SUPPORTED_CONSTRAINT_TYPES:
        raise ValueError(f"Invalid constraint_type: {constraint_type}")
    if operator not in SUPPORTED_OPERATORS:
        raise ValueError(f"Invalid operator: {operator}")

    cat = normalize_category(category)
    value_json = json.dumps(value)
    now_iso = datetime.now(timezone.utc).isoformat()

    async with begin_immediate(db):
        cursor = await db.execute(
            "INSERT INTO rejection_notes "
            "(trip_id, category, constraint_type, field, operator, value_json, raw_quote, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (trip_id, cat, constraint_type, field, operator, value_json, raw_quote, now_iso),
        )
        note_id = cursor.lastrowid

    async with db.execute(
        "SELECT note_id, trip_id, category, constraint_type, field, operator, "
        "value_json, raw_quote, created_at FROM rejection_notes WHERE note_id = ?",
        (note_id,),
    ) as cur:
        row = await cur.fetchone()
    result = dict(row)
    result["value"] = json.loads(result["value_json"])
    return result


async def get_rejection_notes(
    db: aiosqlite.Connection,
    trip_id: str,
    category: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch active rejection notes for a trip (optionally filtered by category or ALL)."""
    if category is not None:
        cat = normalize_category(category)
        query = (
            "SELECT note_id, trip_id, category, constraint_type, field, operator, "
            "value_json, raw_quote, created_at FROM rejection_notes "
            "WHERE trip_id = ? AND category IN (?, 'ALL') ORDER BY note_id ASC"
        )
        params: tuple[Any, ...] = (trip_id, cat)
    else:
        query = (
            "SELECT note_id, trip_id, category, constraint_type, field, operator, "
            "value_json, raw_quote, created_at FROM rejection_notes "
            "WHERE trip_id = ? ORDER BY note_id ASC"
        )
        params = (trip_id,)

    async with db.execute(query, params) as cur:
        rows = await cur.fetchall()

    notes: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["value"] = json.loads(item["value_json"])
        notes.append(item)
    return notes


def _compute_total_price_paise(
    item: dict[str, Any],
    category: str,
    nights: int,
    travelers_count: int,
) -> int:
    if category == "HOTEL":
        return int(item["price_per_night_paise"]) * max(1, nights)
    if category == "TRANSFER":
        return int(item["price_paise"])
    return int(item["price_paise"]) * max(1, travelers_count)


def _activity_window(start_iso: str, start_hour: float, duration_mins: int) -> tuple[datetime, datetime]:
    base_dt = datetime.fromisoformat(start_iso)
    hours = int(start_hour)
    mins = int(round((start_hour - hours) * 60))
    act_start = base_dt.replace(hour=hours, minute=mins, second=0, microsecond=0)
    act_end = act_start + timedelta(minutes=duration_mins)
    return act_start, act_end


def _composite_score(
    item: dict[str, Any],
    category: str,
    min_price: int,
    max_price: int,
    min_dur: int,
    max_dur: int,
    prefer_nonstop: bool,
    penalty: float,
) -> float:
    price = item["_total_price_paise"]
    price_norm = 1.0 - ((price - min_price) / max(1, max_price - min_price))

    if category in ("FLIGHT", "TRAIN", "BUS"):
        dur_norm = 1.0 - ((item["duration_mins"] - min_dur) / max(1, max_dur - min_dur))
        nonstop_bonus = 0.30 if (item["stops"] == 0 and prefer_nonstop) else (0.18 if item["stops"] == 0 else 0.0)
        score = 0.45 * price_norm + 0.35 * dur_norm + nonstop_bonus
    elif category == "HOTEL":
        rating_norm = (item["rating"] - 3.5) / 1.5
        dist_norm = max(0.0, 1.0 - (item["distance_to_center_km"] / 5.0))
        score = 0.40 * price_norm + 0.40 * rating_norm + 0.20 * dist_norm
    else:
        rating_norm = (item["rating"] - 3.5) / 1.5
        score = 0.50 * price_norm + 0.50 * rating_norm

    return score - penalty


def _infer_subday_window_or_hours(
    start_iso: str,
    end_iso: str,
) -> tuple[str | None, tuple[float, float] | None]:
    """Infer canonical time_window or sub-day (start_hr, end_hr) span from start_iso/end_iso."""
    if not start_iso or not end_iso:
        return None, None
    try:
        s_dt = datetime.fromisoformat(start_iso)
        e_dt = datetime.fromisoformat(end_iso)
    except ValueError:
        return None, None

    day_diff = (e_dt.date() - s_dt.date()).days
    s_hr = s_dt.hour + s_dt.minute / 60.0
    e_hr = e_dt.hour + e_dt.minute / 60.0

    # Full-day or multi-day ranges do not impose a time-of-day filter
    if day_diff > 1:
        return None, None
    if day_diff == 1:
        # Only treat overnight late_night window (e.g. 22:00..04:59 next day) as sub-day
        if s_hr >= 22.0 and e_hr <= 5.0:
            return "late_night", None
        return None, None
    if (s_hr == 0.0 and e_hr == 0.0) or (s_hr == 0.0 and e_hr >= 23.0):
        return None, None
    if e_hr <= s_hr:
        return None, None

    if 5.0 <= s_hr < 12.0 and e_hr <= 12.0:
        return "morning", None
    if 12.0 <= s_hr < 17.0 and e_hr <= 17.0:
        return "afternoon", None
    if 17.0 <= s_hr < 22.0 and e_hr <= 22.0:
        return "evening", None
    if s_hr >= 22.0 or e_hr <= 5.0:
        return "late_night", None
    return None, (s_hr, e_hr)


def _build_tradeoff(
    opt: dict[str, Any],
    cheapest: dict[str, Any],
    category: str,
) -> str:
    if opt["option_id"] == cheapest["option_id"]:
        return f"Cheapest option at {_format_rupees(opt['_total_price_paise'])}"

    diff = opt["_total_price_paise"] - cheapest["_total_price_paise"]
    diff_str = _format_rupees(diff)

    if category in ("FLIGHT", "TRAIN", "BUS"):
        saved = cheapest["duration_mins"] - opt["duration_mins"]
        if category == "FLIGHT" and opt["stops"] == 0 and cheapest["stops"] > 0 and saved > 0:
            return f"Non-stop, saves {saved} mins for {diff_str} more"
        if saved > 0:
            return f"Saves {saved} mins for {diff_str} more"
        if opt["cancel_fee_bps"] < cheapest["cancel_fee_bps"]:
            return f"Lower cancel fee for {diff_str} more"
        return f"Better schedule for {diff_str} more"

    if category == "HOTEL":
        if opt["rating"] > cheapest["rating"]:
            return f"Rated {opt['rating']:.1f}★ vs {cheapest['rating']:.1f}★ for {diff_str} more"
        if opt["distance_to_center_km"] < cheapest["distance_to_center_km"]:
            return f"Closer to center ({opt['distance_to_center_km']} km) for {diff_str} more"
        return f"Upgraded stay for {diff_str} more"

    if opt.get("rating", 0.0) > cheapest.get("rating", 0.0):
        return f"Higher rated ({opt['rating']:.1f}★) for {diff_str} more"
    return f"Upgraded option for {diff_str} more"


def _format_hour_ampm(hour_float: float) -> str:
    total_mins = int(round(hour_float * 60)) % (24 * 60)
    hh24, mm = divmod(total_mins, 60)
    period = "AM" if hh24 < 12 else "PM"
    hh12 = hh24 % 12 or 12
    return f"{hh12}:{mm:02d} {period}"


def _build_spoken_summary(
    opt: dict[str, Any],
    archetype: str,
    category: str,
    option_num: int = 1,
) -> str:
    label = archetype.replace("_", " ").title()
    price_str = _format_rupees(opt["_total_price_paise"])

    if category in ("FLIGHT", "TRAIN", "BUS"):
        dep_time = _format_hour_ampm(float(opt["departure_hour"]))
        short_name = (
            f"{opt['airline']} {opt['flight_number']}"
            if category == "FLIGHT" and "airline" in opt and "flight_number" in opt
            else opt["title"].split(" (")[0]
        )
        candidate = f"Option {option_num}, {label}: {short_name}, {dep_time}, {price_str}."
        if len(candidate.split()) >= 12:
            candidate = f"Option {option_num}, {label}: {dep_time}, {price_str}."
        return candidate

    if category == "HOTEL":
        locality = opt.get("locality", "Central")
        candidate = f"Option {option_num}, {label}: {opt['title']}, {locality}, {price_str}."
        if len(candidate.split()) >= 12:
            candidate = f"Option {option_num}, {label}: {locality}, {price_str}."
        return candidate

    if category == "ACTIVITY":
        dep_time = _format_hour_ampm(float(opt["start_hour"]))
        locality = opt.get("locality", "Central")
        candidate = f"Option {option_num}, {label}: {locality}, {dep_time}, {price_str}."
        if len(candidate.split()) >= 12:
            candidate = f"Option {option_num}, {label}: {dep_time}, {price_str}."
        return candidate

    # TRANSFER
    candidate = f"Option {option_num}, {label}: {opt['title']}, {price_str}."
    if len(candidate.split()) >= 12:
        candidate = f"Option {option_num}, {label}: {price_str}."
    return candidate


async def search_top_three_options(
    db: aiosqlite.Connection,
    trip_id: str,
    category: str,
    destination: str,
    start_iso: str,
    end_iso: str,
    origin: str | None = None,
    nights: int = 1,
    travelers_count: int = 1,
    prefer_nonstop: bool = False,
    time_window: str | None = None,
    allow_over_budget_fallback: bool = False,
) -> RuleOfThreeResult:
    """Filter catalog options by budget, rejection notes, overlap, and time_window, then return Rule-of-Three."""
    cat = normalize_category(category)
    norm_tw = normalize_time_window(time_window)
    logger.info(
        "search_top_three_options trip_id=%s category=%r->%s origin=%r destination=%r time_window=%r",
        trip_id,
        category,
        cat,
        origin,
        destination,
        norm_tw,
    )
    summary = await get_ledger_summary(db, trip_id)
    available_paise = int(summary["available_paise"])
    if travelers_count <= 1:
        async with db.execute(
            "SELECT COUNT(*) AS cnt FROM travelers WHERE trip_id = ?",
            (trip_id,),
        ) as cur:
            row = await cur.fetchone()
        recorded_travelers = int(row["cnt"]) if row is not None else 0
        if recorded_travelers > 1:
            travelers_count = recorded_travelers
            logger.info(
                "Auto-applied recorded traveler count=%d for trip_id=%s",
                travelers_count,
                trip_id,
            )
    category_budgets = await get_category_budgets(db, trip_id)
    category_cap_paise = category_budgets.get(cat)
    effective_cap_paise = (
        min(available_paise, category_cap_paise)
        if category_cap_paise is not None
        else available_paise
    )

    dep_date_clean = start_iso.split("T", 1)[0] if start_iso else None
    raw_options = get_catalog_options(
        cat,
        destination,
        origin=origin,
        departure_date=dep_date_clean,
    )
    screened_count = len(raw_options)
    dropped_summary: list[str] = []

    # Step A: Budget ceiling (overall available + optional category cap)
    all_priced: list[dict[str, Any]] = []
    within_budget: list[dict[str, Any]] = []
    budget_dropped_prices: list[int] = []
    category_cap_dropped = 0
    for raw in raw_options:
        opt = dict(raw)
        total_price = _compute_total_price_paise(opt, cat, nights, travelers_count)
        opt["_total_price_paise"] = total_price
        in_cap = total_price <= effective_cap_paise
        opt["_within_budget"] = in_cap
        opt["_budget_shortfall_paise"] = max(0, total_price - effective_cap_paise)
        all_priced.append(opt)
        if in_cap:
            within_budget.append(opt)
        else:
            budget_dropped_prices.append(total_price)
            if category_cap_paise is not None and total_price > category_cap_paise and total_price <= available_paise:
                category_cap_dropped += 1

    overall_dropped = len(budget_dropped_prices) - category_cap_dropped
    if overall_dropped > 0:
        dropped_summary.append(
            f"{overall_dropped} options dropped: exceeded remaining budget of {_format_rupees(available_paise)}"
        )
    if category_cap_dropped > 0 and category_cap_paise is not None:
        dropped_summary.append(
            f"{category_cap_dropped} options dropped: exceeded {cat} category budget cap of {_format_rupees(category_cap_paise)}"
        )

    budget_exceeded = False
    budget_warning: str | None = None
    if not within_budget and all_priced and allow_over_budget_fallback:
        budget_exceeded = True
        min_shortfall = min(o["_budget_shortfall_paise"] for o in all_priced)
        budget_warning = (
            f"All {cat} options exceed remaining cap of {_format_rupees(effective_cap_paise)} "
            f"for {travelers_count} traveler(s) (minimum shortfall {_format_rupees(min_shortfall)}); "
            "showing lowest-cost options flagged over budget."
        )
        survivors = list(all_priced)
    else:
        survivors = list(within_budget)

    # Step B: Persistent Rejection Notes
    notes = await get_rejection_notes(db, trip_id, cat)
    honored_notes: list[str] = []

    for note in notes:
        honored_notes.append(note["raw_quote"])
        if note["constraint_type"] == "hard_filter":
            kept: list[dict[str, Any]] = []
            dropped_count = 0
            for opt in survivors:
                if _matches_constraint(opt, note["field"], note["operator"], note["value"]):
                    kept.append(opt)
                else:
                    dropped_count += 1
            survivors = kept
            if dropped_count > 0:
                dropped_summary.append(
                    f"{dropped_count} options dropped: {note['raw_quote']}"
                )

    # Compute soft penalties on surviving options
    for opt in survivors:
        penalty = 0.0
        for note in notes:
            if note["constraint_type"] == "soft_penalty":
                if not _matches_constraint(opt, note["field"], note["operator"], note["value"]):
                    penalty += 0.35
        opt["_soft_penalty"] = penalty

    # Step C: Itinerary Overlap Guard (ACTIVITY)
    if cat == "ACTIVITY" and survivors:
        async with db.execute(
            "SELECT start_iso, end_iso FROM itinerary_items "
            "WHERE trip_id = ? AND category = 'ACTIVITY' "
            "AND status IN ('HELD', 'CONFIRMED', 'MODIFIED')",
            (trip_id,),
        ) as cur:
            booked_rows = await cur.fetchall()

        booked_windows = [
            (datetime.fromisoformat(r["start_iso"]), datetime.fromisoformat(r["end_iso"]))
            for r in booked_rows
        ]
        if booked_windows:
            non_overlapping: list[dict[str, Any]] = []
            overlap_dropped = 0
            for opt in survivors:
                c_start, c_end = _activity_window(start_iso, opt["start_hour"], opt["duration_mins"])
                overlaps = any(c_start < b_end and c_end > b_start for b_start, b_end in booked_windows)
                if overlaps:
                    overlap_dropped += 1
                else:
                    non_overlapping.append(opt)
            survivors = non_overlapping
            if overlap_dropped > 0:
                dropped_summary.append(
                    f"{overlap_dropped} activities dropped: overlapped existing itinerary"
                )

    # Step D: Time-Window Matching & Graceful Constraint Relaxation
    if not survivors:
        shortfall: int | None = None
        if budget_dropped_prices and not within_budget:
            shortfall = min(budget_dropped_prices) - available_paise
        raise NoFeasibleOptionsError(
            f"No feasible {cat} options found for {destination}",
            screened_count=screened_count,
            dropped_reasons=dropped_summary,
            shortfall_paise=shortfall,
        )

    exact_time_match = True
    fallback_reason: str | None = None
    alternative_modes_in_window: list[str] = []

    subday_range: tuple[float, float] | None = None
    effective_tw = norm_tw
    if cat in ("FLIGHT", "TRAIN", "BUS") and effective_tw is None:
        effective_tw, subday_range = _infer_subday_window_or_hours(start_iso, end_iso)

    if cat in ("FLIGHT", "TRAIN", "BUS") and effective_tw is not None:
        alternative_modes_in_window = alternative_modes_for_window(cat, effective_tw)
        in_window = [
            opt
            for opt in survivors
            if opt.get("time_window") == effective_tw
            or classify_time_window(float(opt["departure_hour"])) == effective_tw
        ]
        if in_window:
            survivors = in_window
        else:
            exact_time_match = False
            mode_label = {"FLIGHT": "flight", "TRAIN": "train", "BUS": "bus"}[cat]
            dep_date_str = dep_date_clean or "the requested date"
            fallback_reason = (
                f"No {mode_label} departures in the {effective_tw} window on {dep_date_str}; "
                f"showing the 3 closest {mode_label} options."
            )
            ranked_by_proximity = sorted(
                survivors,
                key=lambda o: (
                    distance_to_time_window_hours(float(o["departure_hour"]), effective_tw),
                    o["_total_price_paise"],
                    o["option_id"],
                ),
            )
            survivors = ranked_by_proximity[: min(len(ranked_by_proximity), 6)]
    elif cat in ("FLIGHT", "TRAIN", "BUS") and subday_range is not None:
        s_hr, e_hr = subday_range
        in_range = [
            opt
            for opt in survivors
            if s_hr <= float(opt["departure_hour"]) <= e_hr
        ]
        if in_range:
            survivors = in_range
        else:
            exact_time_match = False
            mode_label = {"FLIGHT": "flight", "TRAIN": "train", "BUS": "bus"}[cat]
            dep_date_str = dep_date_clean or "the requested date"
            fallback_reason = (
                f"No {mode_label} departures in the requested time span on {dep_date_str}; "
                f"showing the 3 closest {mode_label} options."
            )
            mid_hr = (s_hr + e_hr) / 2.0
            ranked_by_proximity = sorted(
                survivors,
                key=lambda o: (
                    abs(float(o["departure_hour"]) - mid_hr),
                    o["_total_price_paise"],
                    o["option_id"],
                ),
            )
            survivors = ranked_by_proximity[: min(len(ranked_by_proximity), 6)]

    # Step E: Rule-of-Three Archetypes

    min_price = min(o["_total_price_paise"] for o in survivors)
    max_price = max(o["_total_price_paise"] for o in survivors)
    min_dur = min(o.get("duration_mins", 0) for o in survivors)
    max_dur = max(o.get("duration_mins", 0) for o in survivors)

    for opt in survivors:
        opt["_score"] = _composite_score(
            opt,
            cat,
            min_price=min_price,
            max_price=max_price,
            min_dur=min_dur,
            max_dur=max_dur,
            prefer_nonstop=prefer_nonstop,
            penalty=opt["_soft_penalty"],
        )

    picked: list[tuple[str, dict[str, Any]]] = []
    used_ids: set[str] = set()

    # 1. best_value
    cheapest_opt = min(
        survivors,
        key=lambda o: (o["_total_price_paise"], -o.get("rating", 0.0), o.get("duration_mins", 0), o["option_id"]),
    )
    picked.append(("best_value", cheapest_opt))
    used_ids.add(cheapest_opt["option_id"])

    # 2. balanced
    remaining = [o for o in survivors if o["option_id"] not in used_ids]
    if remaining:
        balanced_opt = max(remaining, key=lambda o: (o["_score"], -o["_total_price_paise"], o["option_id"]))
        picked.append(("balanced", balanced_opt))
        used_ids.add(balanced_opt["option_id"])

    # 3. convenience
    remaining = [o for o in survivors if o["option_id"] not in used_ids]
    if remaining:
        if cat in ("FLIGHT", "TRAIN", "BUS"):
            conv_opt = min(remaining, key=lambda o: (o["stops"], o["duration_mins"], o["_total_price_paise"], o["option_id"]))
        elif cat == "HOTEL":
            conv_opt = min(remaining, key=lambda o: (-o["rating"], o["distance_to_center_km"], o["_total_price_paise"], o["option_id"]))
        else:
            conv_opt = min(remaining, key=lambda o: (-o["rating"], o["duration_mins"], o["_total_price_paise"], o["option_id"]))
        picked.append(("convenience", conv_opt))
        used_ids.add(conv_opt["option_id"])

    ranked_options = [
        RankedOption(
            archetype=arch,  # type: ignore[arg-type]
            option_id=opt["option_id"],
            title=opt["title"],
            total_price_paise=opt["_total_price_paise"],
            total_price_rupees=format_rupees_decimal(opt["_total_price_paise"]),
            cancel_fee_bps=opt["cancel_fee_bps"],
            tradeoff_vs_cheapest=_build_tradeoff(opt, cheapest_opt, cat),
            spoken_summary=_build_spoken_summary(opt, arch, cat, option_num=idx),
            time_window=opt.get("time_window"),
            within_budget=bool(opt.get("_within_budget", True)),
            budget_shortfall_paise=int(opt.get("_budget_shortfall_paise", 0)),
        )
        for idx, (arch, opt) in enumerate(picked, start=1)
    ]

    return RuleOfThreeResult(
        options=ranked_options,
        screened_count=screened_count,
        dropped_summary=dropped_summary,
        honored_rejection_notes=honored_notes,
        exact_time_match=exact_time_match,
        fallback_reason=fallback_reason,
        alternative_modes_in_window=alternative_modes_in_window,
        budget_exceeded=budget_exceeded,
        budget_warning=budget_warning,
    )
