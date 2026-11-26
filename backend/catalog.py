"""Deterministic Indian travel catalog with all prices in integer paise."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

_ROUTE_ALIASES: dict[str, str] = {
    "blr": "BLR",
    "bengaluru": "BLR",
    "bangalore": "BLR",
    "goa": "GOA",
    "goi": "GOA",
    "del": "DEL",
    "delhi": "DEL",
    "new delhi": "DEL",
    "jai": "JAI",
    "jaipur": "JAI",
    "bom": "BOM",
    "mumbai": "BOM",
    "bombay": "BOM",
    "cok": "COK",
    "kochi": "COK",
    "cochin": "COK",
    "hyd": "HYD",
    "hyderabad": "HYD",
    "coorg": "COORG",
    "kodagu": "COORG",
    "madikeri": "COORG",
}

_CATEGORY_ALIASES: dict[str, str] = {
    "flight": "FLIGHT",
    "flights": "FLIGHT",
    "hotel": "HOTEL",
    "hotels": "HOTEL",
    "activity": "ACTIVITY",
    "activities": "ACTIVITY",
    "all": "ALL",
}


def normalize_category(category: str) -> str:
    """Normalize category inputs like 'flight', 'flights', 'HOTEL', 'activities'."""
    key = category.strip().lower()
    return _CATEGORY_ALIASES.get(key, category.strip().upper())


def _normalize_place(place: str | None) -> str:
    if not place:
        return ""
    raw = place.strip().lower()
    if raw in _ROUTE_ALIASES:
        return _ROUTE_ALIASES[raw]

    # Handle formats like "Bengaluru (BLR)" or "Goa, India"
    paren_match = re.match(r"^([^(]+?)\s*\(([^)]+)\)$", raw)
    if paren_match:
        name_part = paren_match.group(1).strip()
        code_part = paren_match.group(2).strip()
        if code_part in _ROUTE_ALIASES:
            return _ROUTE_ALIASES[code_part]
        if name_part in _ROUTE_ALIASES:
            return _ROUTE_ALIASES[name_part]
        return code_part.upper() if len(code_part) <= 5 else name_part.upper()

    comma_part = raw.split(",", 1)[0].strip()
    if comma_part in _ROUTE_ALIASES:
        return _ROUTE_ALIASES[comma_part]

    return raw.upper()


def _build_flights_for_route(
    origin: str, dest: str, base_paise: int, base_mins: int
) -> list[dict[str, Any]]:
    prefix = f"{origin}-{dest}"
    specs = [
        # 3 early-morning red-eyes (< 8.0)
        ("IndiGo", "6E-101", 5.25, base_mins, 0, int(base_paise * 0.78), 2500, False, ["Early red-eye", "Non-stop"]),
        ("Air India Express", "IX-204", 5.75, base_mins + 10, 0, int(base_paise * 0.82), 2000, False, ["Budget morning", "Non-stop"]),
        ("Akasa Air", "QP-309", 6.5, base_mins + 5, 0, int(base_paise * 0.86), 1500, False, ["Dawn departure", "Non-stop"]),
        # 2 1-stop layovers (cheaper/mid, longer duration)
        ("IndiGo", "6E-412", 8.5, base_mins + 95, 1, int(base_paise * 0.90), 1500, False, ["1-stop layover", "Morning"]),
        ("Air India", "AI-518", 11.25, base_mins + 115, 1, int(base_paise * 0.95), 1000, False, ["1-stop", "Free meal"]),
        # 3 mid-morning / afternoon nonstops
        ("Akasa Air", "QP-622", 9.25, base_mins, 0, int(base_paise * 1.05), 1000, False, ["Mid-morning", "Non-stop"]),
        ("IndiGo", "6E-735", 10.5, base_mins - 5, 0, int(base_paise * 1.12), 1000, False, ["Fastest non-stop", "On-time"]),
        ("Air India", "AI-840", 14.0, base_mins, 0, int(base_paise * 1.20), 500, True, ["Afternoon non-stop", "Baggage 25kg"]),
        # 2 premium flexible fares
        ("Air India", "AI-901", 9.75, base_mins - 5, 0, int(base_paise * 1.45), 0, True, ["Zero cancel fee", "Flexible"]),
        ("IndiGo", "6E-990", 16.5, base_mins, 0, int(base_paise * 1.35), 250, True, ["Stretch seat", "Low cancel fee"]),
    ]
    flights: list[dict[str, Any]] = []
    for idx, (airline, fnum, dep_hr, dur, stops, price, fee_bps, refl, hl) in enumerate(specs, start=1):
        hh = int(dep_hr)
        mm = int(round((dep_hr - hh) * 60))
        flights.append(
            {
                "option_id": f"FLT-{prefix}-{idx:02d}",
                "category": "FLIGHT",
                "origin": origin,
                "destination": dest,
                "airline": airline,
                "flight_number": fnum,
                "departure_hour": dep_hr,
                "duration_mins": dur,
                "stops": stops,
                "price_paise": price,
                "cancel_fee_bps": fee_bps,
                "refundable": refl,
                "title": f"{airline} {fnum} ({hh:02d}:{mm:02d})",
                "highlights": hl,
            }
        )
    return flights


def _build_flights() -> list[dict[str, Any]]:
    """Seed 10 flights per route (BLR-GOA, DEL-JAI, BOM-COK, HYD-COORG)."""
    routes = [
        ("BLR", "GOA", 420_000, 75),
        ("DEL", "JAI", 350_000, 55),
        ("BOM", "COK", 480_000, 110),
        ("HYD", "COORG", 390_000, 80),
    ]
    flights: list[dict[str, Any]] = []
    for origin, dest, base_paise, base_mins in routes:
        flights.extend(_build_flights_for_route(origin, dest, base_paise, base_mins))
    return flights


def _build_hotels_for_dest(code: str, label: str, base_night: int) -> list[dict[str, Any]]:
    specs = [
        ("hostel", f"Zostel {label} Hub", 4.1, 1.2, int(base_night * 0.35), 1000, ["wifi", "veg_breakfast"], ["Social dorms", "Central"]),
        ("hostel", f"Backpacker Panda {label}", 3.7, 2.8, int(base_night * 0.28), 2000, ["wifi"], ["Ultra-budget", "Lockers"]),
        ("budget_hotel", f"Treebo Trend {label} Inn", 4.0, 1.8, int(base_night * 0.65), 1000, ["wifi", "veg_breakfast"], ["Clean rooms", "Value stay"]),
        ("budget_hotel", f"FabHotel Prime {label}", 4.2, 0.9, int(base_night * 0.78), 500, ["wifi", "veg_breakfast", "free_cancellation"], ["Near center", "Veg breakfast"]),
        ("boutique", f"The Verandah {label}", 4.6, 1.1, int(base_night * 1.15), 500, ["wifi", "veg_breakfast", "quiet_zone", "free_cancellation"], ["Quiet zone", "Heritage charm"]),
        ("boutique", f"Saffron Courtyard {label}", 4.5, 0.6, int(base_night * 1.25), 0, ["wifi", "veg_breakfast", "pool", "free_cancellation"], ["Walkable center", "Zero cancel fee"]),
        ("resort", f"Palm Grove Resort {label}", 4.8, 3.5, int(base_night * 1.65), 500, ["wifi", "veg_breakfast", "pool", "quiet_zone"], ["Pool & spa", "Quiet retreat"]),
        ("resort", f"Grand Imperial {label}", 4.9, 2.0, int(base_night * 2.10), 0, ["wifi", "veg_breakfast", "pool", "quiet_zone", "free_cancellation"], ["Luxury resort", "Top rated"]),
    ]
    hotels: list[dict[str, Any]] = []
    for idx, (ptype, title, rating, dist, price, fee_bps, amenities, hl) in enumerate(specs, start=1):
        hotels.append(
            {
                "option_id": f"HTL-{code}-{idx:02d}",
                "category": "HOTEL",
                "destination": code,
                "property_type": ptype,
                "rating": rating,
                "distance_to_center_km": dist,
                "price_per_night_paise": price,
                "cancel_fee_bps": fee_bps,
                "amenities": amenities,
                "title": title,
                "highlights": hl,
            }
        )
    return hotels


def _build_hotels() -> list[dict[str, Any]]:
    """Seed 8 hotels per destination (GOA, JAI, COK, COORG)."""
    dests = [
        ("GOA", "Goa", 300_000),
        ("JAI", "Jaipur", 260_000),
        ("COK", "Kochi", 280_000),
        ("COORG", "Coorg", 320_000),
    ]
    hotels: list[dict[str, Any]] = []
    for code, label, base_night in dests:
        hotels.extend(_build_hotels_for_dest(code, label, base_night))
    return hotels


def _build_activities_for_dest(code: str, label: str, base_paise: int) -> list[dict[str, Any]]:
    specs = [
        ("culture", 9.0, 120, int(base_paise * 0.55), 0, 4.3, f"{label} Heritage Walk", ["Guided walk", "Free cancel"]),
        ("food", 11.5, 150, int(base_paise * 0.75), 500, 4.6, f"{label} Street Food Trail", ["Local tastings", "Veg friendly"]),
        ("adventure", 8.0, 180, int(base_paise * 1.15), 1000, 4.7, f"{label} Morning Expedition", ["Small group", "Gear included"]),
        ("relaxation", 16.0, 90, int(base_paise * 0.90), 500, 4.5, f"{label} Sunset Lounge & Spa", ["Evening unwind", "Scenic view"]),
        ("culture", 14.0, 120, int(base_paise * 0.80), 0, 4.4, f"{label} Artisan Workshop", ["Hands-on craft", "Take-home"]),
        ("adventure", 10.0, 210, int(base_paise * 1.45), 1000, 4.8, f"{label} Private Scenic Tour", ["Private guide", "Top rated"]),
        ("food", 19.0, 120, int(base_paise * 1.10), 500, 4.7, f"{label} Chef's Tasting Dinner", ["Curated menu", "Evening"]),
        ("relaxation", 7.0, 90, int(base_paise * 0.45), 0, 4.2, f"{label} Sunrise Yoga Session", ["Early morning", "All levels"]),
    ]
    activities: list[dict[str, Any]] = []
    for idx, (atype, start_hr, dur, price, fee_bps, rating, title, hl) in enumerate(specs, start=1):
        activities.append(
            {
                "option_id": f"ACT-{code}-{idx:02d}",
                "category": "ACTIVITY",
                "destination": code,
                "activity_type": atype,
                "start_hour": start_hr,
                "duration_mins": dur,
                "price_paise": price,
                "cancel_fee_bps": fee_bps,
                "rating": rating,
                "title": title,
                "highlights": hl,
            }
        )
    return activities


def _build_activities() -> list[dict[str, Any]]:
    """Seed 8 activities per destination (GOA, JAI, COK, COORG)."""
    dests = [
        ("GOA", "Goa", 120_000),
        ("JAI", "Jaipur", 100_000),
        ("COK", "Kochi", 110_000),
        ("COORG", "Coorg", 130_000),
    ]
    activities: list[dict[str, Any]] = []
    for code, label, base_paise in dests:
        activities.extend(_build_activities_for_dest(code, label, base_paise))
    return activities


CATALOG: dict[str, list[dict[str, Any]]] = {
    "FLIGHT": _build_flights(),
    "HOTEL": _build_hotels(),
    "ACTIVITY": _build_activities(),
}


def load_catalog_json(path: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Load a catalog JSON file from disk."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data


def _seed_int(key: str, low: int, high: int) -> int:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    val = int(digest[:8], 16)
    return low + (val % (high - low + 1))


def _display_label(place: str, code: str) -> str:
    clean = re.sub(r"\s*\([^)]*\)", "", place).strip()
    return clean.title() if clean else code


def get_flights(destination: str, origin: str | None = None) -> list[dict[str, Any]]:
    """Return raw flight options for a destination and optional origin (with deterministic fallback)."""
    dest_norm = _normalize_place(destination)
    orig_norm = _normalize_place(origin) if origin else None
    matches = [
        dict(item)
        for item in CATALOG["FLIGHT"]
        if item["destination"] == dest_norm and (orig_norm is None or item["origin"] == orig_norm)
    ]
    if matches:
        return matches

    eff_orig = orig_norm or "DEL"
    if eff_orig == dest_norm:
        eff_orig = "BLR" if dest_norm != "BLR" else "DEL"
    base_paise = _seed_int(f"flight:{eff_orig}-{dest_norm}", 360_000, 540_000)
    base_mins = _seed_int(f"dur:{eff_orig}-{dest_norm}", 65, 135)
    return _build_flights_for_route(eff_orig, dest_norm, base_paise, base_mins)


def get_hotels(destination: str) -> list[dict[str, Any]]:
    """Return raw hotel options for a destination (with deterministic fallback)."""
    dest_norm = _normalize_place(destination)
    matches = [dict(item) for item in CATALOG["HOTEL"] if item["destination"] == dest_norm]
    if matches:
        return matches

    base_night = _seed_int(f"hotel:{dest_norm}", 240_000, 360_000)
    return _build_hotels_for_dest(dest_norm, _display_label(destination, dest_norm), base_night)


def get_activities(destination: str) -> list[dict[str, Any]]:
    """Return raw activity options for a destination (with deterministic fallback)."""
    dest_norm = _normalize_place(destination)
    matches = [dict(item) for item in CATALOG["ACTIVITY"] if item["destination"] == dest_norm]
    if matches:
        return matches

    base_paise = _seed_int(f"activity:{dest_norm}", 90_000, 150_000)
    return _build_activities_for_dest(dest_norm, _display_label(destination, dest_norm), base_paise)


def get_catalog_options(
    category: str,
    destination: str,
    origin: str | None = None,
) -> list[dict[str, Any]]:
    """Query raw catalog items by category and route/destination."""
    cat = normalize_category(category)
    if cat == "FLIGHT":
        return get_flights(destination, origin=origin)
    if cat == "HOTEL":
        return get_hotels(destination)
    if cat == "ACTIVITY":
        return get_activities(destination)
    raise ValueError(f"Unsupported category: {category}")
