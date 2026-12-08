"""Deterministic Indian travel catalog with all prices in integer paise."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_ROUTE_ALIASES: dict[str, str] = {
    "blr": "BLR",
    "bengaluru": "BLR",
    "bangalore": "BLR",
    "goa": "GOA",
    "goi": "GOA",
    "gox": "GOA",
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
    "cjb": "CJB",
    "coimbatore": "CJB",
    "coi": "CJB",
    "maa": "MAA",
    "chennai": "MAA",
    "madras": "MAA",
    "ccu": "CCU",
    "kolkata": "CCU",
    "calcutta": "CCU",
    "pnq": "PNQ",
    "pune": "PNQ",
    "poona": "PNQ",
    "amd": "AMD",
    "ahmedabad": "AMD",
    "coorg": "COORG",
    "kodagu": "COORG",
    "madikeri": "COORG",
}

TIME_WINDOWS: tuple[str, ...] = ("morning", "afternoon", "evening", "late_night")
TIME_WINDOW_BOUNDS: dict[str, tuple[float, float]] = {
    "morning": (5.0, 12.0),
    "afternoon": (12.0, 17.0),
    "evening": (17.0, 22.0),
    "late_night": (22.0, 5.0),
}
MODE_ACTIVE_WINDOWS: dict[str, tuple[str, ...]] = {
    "FLIGHT": ("morning", "afternoon", "evening"),   # NO late_night
    "TRAIN": ("morning", "evening", "late_night"),   # NO afternoon
    "BUS": ("afternoon", "evening", "late_night"),   # NO morning
}
_MODE_DISPLAY_NAMES: dict[str, str] = {
    "FLIGHT": "flight",
    "TRAIN": "train",
    "BUS": "bus",
}


def classify_time_window(departure_hour: float) -> str:
    """Classify a 24h decimal departure hour into morning, afternoon, evening, or late_night."""
    hr = float(departure_hour) % 24.0
    if 5.0 <= hr < 12.0:
        return "morning"
    if 12.0 <= hr < 17.0:
        return "afternoon"
    if 17.0 <= hr < 22.0:
        return "evening"
    return "late_night"


_TIME_WINDOW_ALIASES: dict[str, str] = {
    "morning": "morning",
    "early_morning": "morning",
    "dawn": "morning",
    "am": "morning",
    "afternoon": "afternoon",
    "midday": "afternoon",
    "noon": "afternoon",
    "mid_day": "afternoon",
    "evening": "evening",
    "sunset": "evening",
    "dusk": "evening",
    "pm": "evening",
    "late_night": "late_night",
    "latenight": "late_night",
    "night": "late_night",
    "overnight": "late_night",
    "midnight": "late_night",
    "red_eye": "late_night",
}


def normalize_time_window(value: str | None) -> str | None:
    """Safely normalize LLM time-window synonyms into canonical keys; unknown values return None."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    cleaned = re.sub(r"[\s\-]+", "_", value.strip().lower()).strip("_")
    if not cleaned:
        return None
    return _TIME_WINDOW_ALIASES.get(cleaned)


def alternative_modes_for_window(category: str, time_window: str) -> list[str]:
    """Return lowercase transport mode names (other than category) operating in time_window."""
    cat = normalize_category(category)
    return [
        _MODE_DISPLAY_NAMES[mode]
        for mode in ("FLIGHT", "TRAIN", "BUS")
        if mode != cat and time_window in MODE_ACTIVE_WINDOWS[mode]
    ]


def distance_to_time_window_hours(departure_hour: float, time_window: str) -> float:
    """Circular distance in hours from departure_hour to the target [start, end) window."""
    if time_window not in TIME_WINDOW_BOUNDS:
        return 0.0
    if classify_time_window(departure_hour) == time_window:
        return 0.0
    hr = float(departure_hour) % 24.0
    start, end = TIME_WINDOW_BOUNDS[time_window]

    def _circ_dist(a: float, b: float) -> float:
        d = abs(a - b) % 24.0
        return min(d, 24.0 - d)

    return round(min(_circ_dist(hr, start), _circ_dist(hr, end)), 4)

_CATEGORY_ALIASES: dict[str, str] = {
    "flight": "FLIGHT",
    "flights": "FLIGHT",
    "train": "TRAIN",
    "trains": "TRAIN",
    "rail": "TRAIN",
    "bus": "BUS",
    "buses": "BUS",
    "hotel": "HOTEL",
    "hotels": "HOTEL",
    "stay": "HOTEL",
    "activity": "ACTIVITY",
    "activities": "ACTIVITY",
    "transfer": "TRANSFER",
    "transfers": "TRANSFER",
    "cab": "TRANSFER",
    "cabs": "TRANSFER",
    "shuttle": "TRANSFER",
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


_AIRPORT_ALIASES: dict[str, str] = {
    "blr": "BLR",
    "bengaluru": "BLR",
    "bangalore": "BLR",
    "bom": "BOM",
    "mumbai": "BOM",
    "bombay": "BOM",
    "del": "DEL",
    "delhi": "DEL",
    "new delhi": "DEL",
    "hyd": "HYD",
    "hyderabad": "HYD",
    "cok": "COK",
    "kochi": "COK",
    "cochin": "COK",
    "jai": "JAI",
    "jaipur": "JAI",
    "cjb": "CJB",
    "coimbatore": "CJB",
    "coi": "CJB",
    "maa": "MAA",
    "chennai": "MAA",
    "madras": "MAA",
    "ccu": "CCU",
    "kolkata": "CCU",
    "calcutta": "CCU",
    "pnq": "PNQ",
    "pune": "PNQ",
    "poona": "PNQ",
    "amd": "AMD",
    "ahmedabad": "AMD",
    "myq": "MYQ",
    "coorg": "MYQ",
    "kodagu": "MYQ",
    "madikeri": "MYQ",
    "goi": "GOI",
    "dabolim": "GOI",
    "south goa": "GOI",
    "gox": "GOX",
    "mopa": "GOX",
    "north goa": "GOX",
    "goa": "GOA",
}


def normalize_airport_code(place: str | None) -> str:
    """Normalize a city or airport input into an uppercase IATA/metro code."""
    if not place:
        return ""
    raw = place.strip().lower()
    if raw in _AIRPORT_ALIASES:
        return _AIRPORT_ALIASES[raw]

    paren_match = re.match(r"^([^(]+?)\s*\(([^)]+)\)$", raw)
    if paren_match:
        name_part = paren_match.group(1).strip()
        code_part = paren_match.group(2).strip()
        if code_part in _AIRPORT_ALIASES:
            return _AIRPORT_ALIASES[code_part]
        if name_part in _AIRPORT_ALIASES:
            return _AIRPORT_ALIASES[name_part]
        cleaned_code = re.sub(r"[^a-z0-9]", "", code_part).upper()
        if len(cleaned_code) == 3:
            return cleaned_code

    comma_part = raw.split(",", 1)[0].strip()
    if comma_part in _AIRPORT_ALIASES:
        return _AIRPORT_ALIASES[comma_part]

    letters = re.sub(r"[^A-Z0-9]", "", raw.upper())
    return letters[:3] if len(letters) >= 3 else raw.upper()


def _resolve_iata_targets(place: str | None) -> tuple[str, set[str]]:
    """Resolve a city or IATA airport query into (primary_code, allowed_iata_codes)."""
    norm_city = _normalize_place(place)
    norm_iata = normalize_airport_code(place)
    if norm_iata == "GOA" or (norm_city == "GOA" and norm_iata not in ("GOI", "GOX")):
        return "GOA", {"GOI", "GOX"}
    if norm_iata in ("GOI", "GOX"):
        return norm_iata, {norm_iata}
    if norm_city == "COORG" or norm_iata == "MYQ":
        return "MYQ", {"MYQ"}
    code = norm_iata or norm_city
    return code, ({code} if code else set())


_AIRPORT_INFO: dict[str, tuple[str, str, str, str]] = {
    "BLR": ("BLR", "BLR (Kempegowda)", "Kempegowda (BLR)", "Kempegowda International Airport"),
    "BOM": ("BOM", "BOM (Chhatrapati Shivaji)", "Chhatrapati Shivaji (BOM)", "Chhatrapati Shivaji Maharaj International Airport"),
    "DEL": ("DEL", "DEL (Indira Gandhi Intl)", "Indira Gandhi Intl (DEL)", "Indira Gandhi International Airport"),
    "HYD": ("HYD", "HYD (Rajiv Gandhi Intl)", "Rajiv Gandhi Intl (HYD)", "Rajiv Gandhi International Airport"),
    "COK": ("COK", "COK (Cochin Intl)", "Cochin Intl (COK)", "Cochin International Airport"),
    "JAI": ("JAI", "JAI (Jaipur Intl)", "Jaipur Intl (JAI)", "Jaipur International Airport"),
    "CJB": ("CJB", "CJB (Coimbatore Intl)", "Coimbatore (CJB)", "Coimbatore International Airport"),
    "MAA": ("MAA", "MAA (Chennai Intl)", "Chennai (MAA)", "Chennai International Airport"),
    "CCU": ("CCU", "CCU (Netaji Subhas Chandra Bose Intl)", "Kolkata (CCU)", "Netaji Subhas Chandra Bose International Airport"),
    "PNQ": ("PNQ", "PNQ (Pune Intl)", "Pune (PNQ)", "Pune International Airport"),
    "AMD": ("AMD", "AMD (Sardar Vallabhbhai Patel Intl)", "Ahmedabad (AMD)", "Sardar Vallabhbhai Patel International Airport"),
    "COORG": ("MYQ", "MYQ (Mysuru - Coorg Gateway)", "Mysuru (MYQ, Coorg Gateway)", "Mysuru Airport - Coorg Gateway"),
}

_GOA_AIRPORTS: tuple[tuple[str, str, str, str], tuple[str, str, str, str]] = (
    ("GOI", "GOI (Dabolim - South Goa)", "Dabolim (GOI, South Goa)", "Dabolim Airport - South Goa"),
    ("GOX", "GOX (Mopa - North Goa)", "Mopa (GOX, North Goa)", "Mopa Airport - North Goa"),
)


def _airport_for_city(city_code: str, variant_idx: int) -> tuple[str, str, str, str]:
    """Return (airport_code, catalog_airport_label, arrival_display_label, arrival_airport_name) for a city code."""
    code_up = city_code.strip().upper()
    if code_up == "GOA":
        return _GOA_AIRPORTS[0] if (variant_idx % 2 == 1) else _GOA_AIRPORTS[1]
    if code_up == "GOI":
        return _GOA_AIRPORTS[0]
    if code_up == "GOX":
        return _GOA_AIRPORTS[1]
    if code_up in _AIRPORT_INFO:
        return _AIRPORT_INFO[code_up]
    if code_up == "MYQ":
        return _AIRPORT_INFO["COORG"]
    short_code = re.sub(r"[^A-Z0-9]", "", code_up)[:3] or "IND"
    city_label = code_up.title()
    return (
        short_code,
        f"{short_code} ({city_label} Airport)",
        f"{city_label} ({short_code})",
        f"{city_label} Airport",
    )


def format_flight_date_fields(
    iso_str: str,
    dep_hour: float | None = None,
    duration_mins: int | None = None,
) -> dict[str, str]:
    """Format departure_date, 12h departure_time, and ISO-8601 departure/arrival timestamps."""
    dt = datetime.fromisoformat(iso_str)
    if dep_hour is not None:
        total_mins = int(round(float(dep_hour) * 60)) % (24 * 60)
        hh24, mm = divmod(total_mins, 60)
        dep_dt = dt.replace(hour=hh24, minute=mm, second=0, microsecond=0)
    else:
        hh24, mm = dt.hour, dt.minute
        dep_dt = dt.replace(second=0, microsecond=0)
    period = "AM" if hh24 < 12 else "PM"
    hh12 = hh24 % 12 or 12
    result = {
        "departure_date": f"{dt.strftime('%b')} {dt.day}, {dt.year}",
        "departure_date_str": f"{dt.strftime('%A')}, {dt.strftime('%b')} {dt.day}, {dt.year}",
        "departure_time": f"{hh12}:{mm:02d} {period}",
        "departure_time_iso": dep_dt.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if duration_mins is not None:
        arr_dt = dep_dt + timedelta(minutes=int(duration_mins))
        result["arrival_time"] = arr_dt.strftime("%Y-%m-%dT%H:%M:%S")
    return result


def _whole_rupee_paise(paise: int | float) -> int:
    """Return an exact whole-rupee integer in paise (strictly divisible by 100)."""
    val = int(round(paise)) if isinstance(paise, float) else int(paise)
    return ((val + 50) // 100) * 100


def _format_flight_item_id(
    origin_iata: str,
    dest_iata: str,
    flight_number: str,
    departure_date: str,
) -> str:
    """Build strict directional ID: FLI:{origin}:{destination}:{date}:{flight_number}."""
    dep_date_clean = departure_date.split("T", 1)[0]
    fnum_upper = flight_number.strip().upper()
    return f"FLI:{origin_iata}:{dest_iata}:{dep_date_clean}:{fnum_upper}"


def _build_flights_for_route(
    origin: str,
    dest: str,
    base_paise: int,
    base_mins: int,
    include_extra_slots: bool = False,
    departure_date: str = "2026-12-13",
    forced_origin_iata: str | None = None,
    forced_dest_iata: str | None = None,
) -> list[dict[str, Any]]:
    specs = [
        # 3 early-morning red-eyes (morning: 05:00-11:59)
        ("IndiGo", "6E-101", 5.25, base_mins, 0, (base_paise * 78) // 100, 2500, False, ["Early red-eye", "Non-stop"]),
        ("Air India Express", "IX-204", 5.75, base_mins + 10, 0, (base_paise * 82) // 100, 2000, False, ["Budget morning", "Non-stop"]),
        ("Akasa Air", "QP-309", 6.5, base_mins + 5, 0, (base_paise * 86) // 100, 1500, False, ["Dawn departure", "Non-stop"]),
        # Preserve original index ordering so idx=7 -> GOI (6E-735) and idx=8 -> GOX (AI-840); 0 late_night flights
        ("IndiGo", "6E-412", 8.5, base_mins + 95, 1, (base_paise * 88) // 100, 1500, False, ["1-stop layover", "Morning budget"]),
        ("Akasa Air", "QP-622", 10.5, base_mins, 0, (base_paise * 102) // 100, 1000, False, ["Mid-morning", "Non-stop"]),
        ("Air India", "AI-518", 12.25, base_mins + 115, 1, (base_paise * 94) // 100, 1000, False, ["Midday 1-stop", "Free meal"]),
        ("IndiGo", "6E-735", 14 + 40 / 60, base_mins - 5, 0, (base_paise * 112) // 100, 1000, False, ["Fastest non-stop", "Afternoon"]),
        ("Air India", "AI-840", 17 + 20 / 60, base_mins, 0, (base_paise * 120) // 100, 500, True, ["Evening non-stop", "Baggage 25kg"]),
        ("IndiGo", "6E-745", 19.5, base_mins, 0, (base_paise * 118) // 100, 500, True, ["Evening 7:30 PM", "Non-stop"]),
        ("IndiGo", "6E-990", 20.25, base_mins, 0, (base_paise * 130) // 100, 250, True, ["Night non-stop", "Stretch seat"]),
        ("Air India", "AI-901", 15.75, base_mins - 5, 0, (base_paise * 145) // 100, 0, True, ["Zero cancel fee", "Flexible"]),
    ]
    if include_extra_slots:
        specs.extend(
            [
                ("Akasa Air", "QP-708", 13.5, base_mins, 0, (base_paise * 106) // 100, 1000, False, ["Early afternoon", "Non-stop"]),
                ("Air India Express", "IX-415", 16.0, base_mins + 10, 0, (base_paise * 98) // 100, 1500, False, ["Late afternoon", "Non-stop"]),
                ("IndiGo", "6E-812", 18.5, base_mins, 0, (base_paise * 116) // 100, 500, True, ["Evening prime", "Non-stop"]),
                ("Air India", "AI-944", 21.75, base_mins, 0, (base_paise * 124) // 100, 0, True, ["Late evening", "Zero cancel fee"]),
                ("IndiGo", "6E-218", 11.0, base_mins, 0, (base_paise * 108) // 100, 1000, False, ["Late morning", "Non-stop"]),
                ("Akasa Air", "QP-540", 20.75, base_mins, 0, (base_paise * 114) // 100, 500, True, ["Evening value", "Non-stop"]),
                ("IndiGo", "6E-630", 15.25, base_mins, 0, (base_paise * 110) // 100, 500, False, ["Mid-afternoon", "Non-stop"]),
            ]
        )
    flights: list[dict[str, Any]] = []
    dep_date_clean = departure_date.split("T", 1)[0]
    default_date_info = format_flight_date_fields(f"{dep_date_clean}T00:00:00+05:30")
    for idx, (airline, fnum, dep_hr, dur, stops, price, fee_bps, refl, hl) in enumerate(specs, start=1):
        hh = int(dep_hr)
        mm = int(round((dep_hr - hh) * 60))
        arr_total = dep_hr + (dur / 60.0)
        origin_iata, origin_airport_label, _, _ = _airport_for_city(
            forced_origin_iata or origin, idx
        )
        dest_airport_code, dest_airport_label, dest_arrival_display, dest_airport_name = _airport_for_city(
            forced_dest_iata or dest, idx
        )
        route_tag = f"{origin_iata}:{dest_airport_code}:{dep_date_clean}:{fnum.strip().upper()}"
        composite_id = _format_flight_item_id(
            origin_iata, dest_airport_code, fnum, dep_date_clean
        )
        display_name = f"{airline} {fnum} to {dest_arrival_display}"
        time_info = format_flight_date_fields(
            f"{dep_date_clean}T00:00:00+05:30",
            dep_hour=dep_hr,
            duration_mins=dur,
        )
        flight_meta = {
            "origin_airport_code": origin_iata,
            "origin_airport": origin_airport_label,
            "destination_airport_code": dest_airport_code,
            "destination_airport": dest_airport_label,
            "arrival_airport": dest_arrival_display,
            "airport_code": dest_airport_code,
            "arrival_airport_code": dest_airport_code,
            "arrival_airport_name": dest_airport_name,
            "display_name": display_name,
            "departure_date": default_date_info["departure_date"],
            "departure_date_str": default_date_info["departure_date_str"],
            "departure_time": time_info["departure_time_iso"],
            "arrival_time": time_info["arrival_time"],
            "route_tag": route_tag,
            "route_seed": route_tag,
        }
        flights.append(
            {
                "option_id": composite_id,
                "item_id": composite_id,
                "category": "FLIGHT",
                "origin": origin,
                "destination": dest,
                "airline": airline,
                "flight_number": fnum,
                "departure_hour": dep_hr,
                "time_window": classify_time_window(dep_hr),
                "arrival_hour": round(arr_total % 24.0, 2),
                "arrives_next_day": arr_total >= 24.0,
                "duration_mins": dur,
                "stops": stops,
                "price_paise": _whole_rupee_paise(price),
                "cancel_fee_bps": fee_bps,
                "refundable": refl,
                "title": f"{airline} {fnum} ({hh:02d}:{mm:02d})",
                "highlights": hl,
                **flight_meta,
                "metadata": flight_meta,
            }
        )
    return flights


def _build_flights() -> list[dict[str, Any]]:
    """Seed 10 flights per route across bidirectional Indian city pairs."""
    base_routes = [
        ("BLR", "GOA", 420_000, 75),
        ("DEL", "JAI", 350_000, 55),
        ("BOM", "COK", 480_000, 110),
        ("HYD", "COORG", 390_000, 80),
        ("BOM", "GOA", 380_000, 65),
        ("DEL", "GOA", 560_000, 150),
        ("HYD", "GOA", 410_000, 80),
        ("BLR", "JAI", 540_000, 145),
        ("BOM", "JAI", 450_000, 110),
        ("BLR", "COK", 360_000, 70),
        ("DEL", "COK", 620_000, 185),
        ("BLR", "BOM", 430_000, 100),
        ("DEL", "BOM", 510_000, 130),
        ("BLR", "DEL", 550_000, 165),
        ("HYD", "BLR", 340_000, 70),
        ("HYD", "DEL", 490_000, 135),
        ("HYD", "BOM", 390_000, 85),
    ]
    flights: list[dict[str, Any]] = []
    for origin, dest, base_paise, base_mins in base_routes:
        flights.extend(_build_flights_for_route(origin, dest, base_paise, base_mins, include_extra_slots=True))
        flights.extend(_build_flights_for_route(dest, origin, base_paise, base_mins, include_extra_slots=True))
    return flights


_DEST_LOCALITIES: dict[str, list[tuple[str, str]]] = {
    "GOA": [
        ("Baga", "North Goa"),
        ("Calangute", "North Goa"),
        ("Anjuna", "North Goa"),
        ("Panaji", "Central"),
        ("Candolim", "North Goa"),
        ("Colva", "South Goa"),
        ("Palolem", "South Goa"),
        ("Margao", "South Goa"),
    ],
    "JAI": [
        ("MI Road", "Central"),
        ("Bani Park", "Central"),
        ("Pink City", "Central"),
        ("Amer Road", "North Jaipur"),
        ("Malviya Nagar", "South Jaipur"),
        ("C-Scheme", "Central"),
        ("Vaishali Nagar", "West Jaipur"),
        ("Kukas", "North Jaipur"),
    ],
    "COK": [
        ("Fort Kochi", "West Kochi"),
        ("Marine Drive", "Central"),
        ("Mattancherry", "West Kochi"),
        ("Ernakulam", "Central"),
        ("Edappally", "North Kochi"),
        ("Willingdon Island", "Central"),
        ("Vypeen", "North Kochi"),
        ("Kakkanad", "East Kochi"),
    ],
    "COORG": [
        ("Madikeri", "Central"),
        ("Kushalnagar", "North Coorg"),
        ("Virajpet", "South Coorg"),
        ("Pollibetta", "South Coorg"),
        ("Somwarpet", "North Coorg"),
        ("Suntikoppa", "Central"),
        ("Gonikoppal", "South Coorg"),
        ("Siddapur", "Central"),
    ],
    "BLR": [
        ("Indiranagar", "East Bengaluru"),
        ("Koramangala", "South Bengaluru"),
        ("MG Road", "Central"),
        ("Whitefield", "East Bengaluru"),
        ("Jayanagar", "South Bengaluru"),
        ("Hebbal", "North Bengaluru"),
        ("Sadashivanagar", "North Bengaluru"),
        ("HSR Layout", "South Bengaluru"),
    ],
    "BOM": [
        ("Colaba", "South Mumbai"),
        ("Bandra", "West Mumbai"),
        ("Juhu", "West Mumbai"),
        ("Andheri", "West Mumbai"),
        ("Lower Parel", "Central"),
        ("Powai", "Central"),
        ("Marine Lines", "South Mumbai"),
        ("Worli", "South Mumbai"),
    ],
    "DEL": [
        ("Connaught Place", "Central"),
        ("Hauz Khas", "South Delhi"),
        ("Aerocity", "West Delhi"),
        ("Karol Bagh", "Central"),
        ("Chanakyapuri", "Central"),
        ("Greater Kailash", "South Delhi"),
        ("Saket", "South Delhi"),
        ("Civil Lines", "North Delhi"),
    ],
    "HYD": [
        ("Banjara Hills", "Central"),
        ("Jubilee Hills", "West Hyderabad"),
        ("HITEC City", "West Hyderabad"),
        ("Gachibowli", "West Hyderabad"),
        ("Begumpet", "Central"),
        ("Secunderabad", "North Hyderabad"),
        ("Madhapur", "West Hyderabad"),
        ("Charminar", "Old City"),
    ],
    "CJB": [
        ("RS Puram", "West Coimbatore"),
        ("Race Course", "Central"),
        ("Gandhipuram", "Central"),
        ("Peelamedu", "East Coimbatore"),
        ("Saibaba Colony", "North Coimbatore"),
        ("Avinashi Road", "East Coimbatore"),
        ("Singanallur", "South Coimbatore"),
        ("Ukkadam", "South Coimbatore"),
    ],
    "MAA": [
        ("T Nagar", "Central"),
        ("Mylapore", "Central"),
        ("Adyar", "South Chennai"),
        ("Guindy", "South Chennai"),
        ("Nungambakkam", "Central"),
        ("Besant Nagar", "South Chennai"),
        ("Anna Nagar", "North Chennai"),
        ("OMR", "South Chennai"),
    ],
    "CCU": [
        ("Park Street", "Central"),
        ("Ballygunge", "South Kolkata"),
        ("Salt Lake", "East Kolkata"),
        ("New Town", "East Kolkata"),
        ("Alipore", "South Kolkata"),
        ("Esplanade", "Central"),
        ("Gariahat", "South Kolkata"),
        ("Howrah Riverfront", "West Kolkata"),
    ],
    "PNQ": [
        ("Koregaon Park", "Central"),
        ("Kalyani Nagar", "East Pune"),
        ("Shivajinagar", "Central"),
        ("Baner", "West Pune"),
        ("Viman Nagar", "East Pune"),
        ("Deccan Gymkhana", "Central"),
        ("Kothrud", "West Pune"),
        ("Camp", "Central"),
    ],
    "AMD": [
        ("Navrangpura", "Central"),
        ("SG Highway", "West Ahmedabad"),
        ("Satellite", "West Ahmedabad"),
        ("Sabarmati", "North Ahmedabad"),
        ("Prahlad Nagar", "West Ahmedabad"),
        ("CG Road", "Central"),
        ("Bopal", "West Ahmedabad"),
        ("Maninagar", "South Ahmedabad"),
    ],
}

LOCALITY_TO_ZONE: dict[str, str] = {
    loc.lower(): zone
    for entries in _DEST_LOCALITIES.values()
    for loc, zone in entries
}


def _locality_and_zone_for(code: str, label: str, idx: int) -> tuple[str, str]:
    locs = _DEST_LOCALITIES.get(code)
    if locs:
        return locs[idx % len(locs)]
    fallback = [
        (f"{label} Old Town", "Central"),
        (f"North {label}", f"North {label}"),
        (f"South {label}", f"South {label}"),
        (f"{label} Center", "Central"),
    ]
    return fallback[idx % len(fallback)]


def _format_composite_transport_id(
    prefix_tag: str,
    origin_code: str,
    dest_code: str,
    departure_date: str,
    service_code: str,
) -> str:
    dep_date_clean = departure_date.split("T", 1)[0]
    code_up = service_code.strip().upper()
    return f"{prefix_tag}:{origin_code}:{dest_code}:{dep_date_clean}:{code_up}"


def _apply_transport_departure_date(
    item: dict[str, Any],
    prefix_tag: str,
    code_field: str,
    departure_date: str,
) -> dict[str, Any]:
    dep_date_clean = departure_date.split("T", 1)[0] or "2026-12-13"
    orig_code = str(item.get("origin_code") or normalize_airport_code(item["origin"]))
    dest_code = str(item.get("destination_code") or normalize_airport_code(item["destination"]))
    svc_code = str(item[code_field])
    composite_id = _format_composite_transport_id(
        prefix_tag, orig_code, dest_code, dep_date_clean, svc_code
    )
    if item.get("option_id") == composite_id and item.get("item_id") == composite_id:
        return dict(item)
    clone = dict(item)
    route_tag = f"{orig_code}:{dest_code}:{dep_date_clean}:{svc_code.strip().upper()}"
    time_info = format_flight_date_fields(
        f"{dep_date_clean}T00:00:00+05:30",
        dep_hour=float(clone["departure_hour"]),
        duration_mins=int(clone["duration_mins"]),
    )
    clone.update(
        {
            "option_id": composite_id,
            "item_id": composite_id,
            "departure_date": time_info["departure_date"],
            "departure_date_str": time_info["departure_date_str"],
            "departure_time": time_info["departure_time_iso"],
            "arrival_time": time_info["arrival_time"],
            "route_tag": route_tag,
        }
    )
    return clone


def _build_trains_for_route(
    origin: str,
    dest: str,
    base_paise: int,
    base_mins: int,
    departure_date: str = "2026-12-13",
) -> list[dict[str, Any]]:
    orig_code = _resolve_iata_targets(origin)[0] or origin
    dest_code = _resolve_iata_targets(dest)[0] or dest
    dep_date_clean = (departure_date or "2026-12-13").split("T", 1)[0] or "2026-12-13"
    # Intentional gap: morning (05:00-11:59), evening (17:00-21:59), late_night (22:00-04:59); NO afternoon (12:00-16:59)
    specs = [
        ("Vande Bharat Express", "20601", 6.0, base_mins, 1, (base_paise * 130) // 100, 1000, True, ["AC Chair Car", "Fastest rail"]),
        ("Shatabdi Express", "12007", 7.5, base_mins + 35, 2, (base_paise * 110) // 100, 1000, True, ["Breakfast included", "Day train"]),
        ("Jan Shatabdi Express", "12051", 8.75, base_mins + 45, 2, (base_paise * 80) // 100, 500, True, ["Morning AC", "Reserved seating"]),
        ("Intercity Chair Car", "12678", 10.25, base_mins + 55, 2, (base_paise * 85) // 100, 500, True, ["Morning departure", "Reserved seating"]),
        ("Sampark Kranti AC", "12649", 11.5, base_mins + 110, 3, (base_paise * 76) // 100, 500, True, ["Late morning", "3AC sleeper"]),
        ("AC Double Decker", "22625", 17.5, base_mins + 70, 2, (base_paise * 90) // 100, 500, True, ["Early evening", "Reclining seats"]),
        ("Tejas AC Express", "22119", 18.25, base_mins + 15, 1, (base_paise * 120) // 100, 500, True, ["Evening express", "Onboard catering"]),
        ("Duronto AC Express", "12223", 19.75, base_mins + 90, 2, (base_paise * 138) // 100, 0, True, ["Evening sleeper", "Zero cancel fee"]),
        ("Overnight AC 2-Tier", "16595", 21.0, base_mins + 180, 5, (base_paise * 95) // 100, 500, True, ["2AC berth", "Overnight"]),
        ("Superfast AC 3-Tier", "12779", 22.5, base_mins + 140, 4, (base_paise * 70) // 100, 500, True, ["3AC sleeper", "Late night value"]),
        ("Garib Rath AC 3-Tier", "12215", 23.5, base_mins + 125, 3, (base_paise * 72) // 100, 500, True, ["Late night AC", "Budget sleeper"]),
        ("Rajdhani Night Express", "12951", 0.75, base_mins + 20, 1, (base_paise * 128) // 100, 500, True, ["Midnight express", "All-AC berths"]),
        ("Konkan Overnight Mail", "12133", 2.25, base_mins + 150, 4, (base_paise * 75) // 100, 500, True, ["Post-midnight rail", "Confirmed berth"]),
    ]
    trains: list[dict[str, Any]] = []
    for name, num, dep_hr, dur, stops, price, fee_bps, refl, hl in specs:
        hh = int(dep_hr)
        mm = int(round((dep_hr - hh) * 60))
        arr_total = dep_hr + (dur / 60.0)
        composite_id = _format_composite_transport_id("TRN", orig_code, dest_code, dep_date_clean, num)
        route_tag = f"{orig_code}:{dest_code}:{dep_date_clean}:{num.strip().upper()}"
        time_info = format_flight_date_fields(
            f"{dep_date_clean}T00:00:00+05:30",
            dep_hour=dep_hr,
            duration_mins=dur,
        )
        trains.append(
            {
                "option_id": composite_id,
                "item_id": composite_id,
                "route_tag": route_tag,
                "category": "TRAIN",
                "origin": origin,
                "destination": dest,
                "origin_code": orig_code,
                "destination_code": dest_code,
                "operator": "Indian Railways",
                "train_number": num,
                "departure_hour": dep_hr,
                "time_window": classify_time_window(dep_hr),
                "departure_date": time_info["departure_date"],
                "departure_date_str": time_info["departure_date_str"],
                "departure_time": time_info["departure_time_iso"],
                "arrival_time": time_info["arrival_time"],
                "arrival_hour": round(arr_total % 24.0, 2),
                "arrives_next_day": arr_total >= 24.0,
                "duration_mins": dur,
                "stops": stops,
                "price_paise": _whole_rupee_paise(price),
                "cancel_fee_bps": fee_bps,
                "refundable": refl,
                "title": f"{name} {num} ({hh:02d}:{mm:02d})",
                "highlights": hl,
            }
        )
    return trains


def _build_trains() -> list[dict[str, Any]]:
    base_routes = [
        ("BLR", "GOA", 140_000, 480),
        ("DEL", "JAI", 110_000, 260),
        ("BOM", "COK", 180_000, 720),
        ("HYD", "COORG", 130_000, 540),
        ("BOM", "GOA", 125_000, 420),
        ("DEL", "GOA", 210_000, 960),
        ("HYD", "GOA", 145_000, 510),
        ("BLR", "JAI", 195_000, 900),
        ("BOM", "JAI", 160_000, 660),
        ("BLR", "COK", 115_000, 450),
        ("DEL", "COK", 240_000, 1140),
        ("BLR", "BOM", 155_000, 660),
        ("DEL", "BOM", 185_000, 780),
        ("BLR", "DEL", 220_000, 1080),
        ("HYD", "BLR", 110_000, 420),
        ("HYD", "DEL", 190_000, 840),
        ("HYD", "BOM", 135_000, 540),
    ]
    trains: list[dict[str, Any]] = []
    for origin, dest, base_paise, base_mins in base_routes:
        trains.extend(_build_trains_for_route(origin, dest, base_paise, base_mins))
        trains.extend(_build_trains_for_route(dest, origin, base_paise, base_mins))
    return trains


def _build_buses_for_route(
    origin: str,
    dest: str,
    base_paise: int,
    base_mins: int,
    departure_date: str = "2026-12-13",
) -> list[dict[str, Any]]:
    orig_code = _resolve_iata_targets(origin)[0] or origin
    dest_code = _resolve_iata_targets(dest)[0] or dest
    dep_date_clean = (departure_date or "2026-12-13").split("T", 1)[0] or "2026-12-13"
    # Intentional gap: afternoon (12:00-16:59), evening (17:00-21:59), late_night (22:00-04:59); NO morning (05:00-11:59)
    specs = [
        ("GreenLine AC Semi-Sleeper", "GRN-712", 12.5, base_mins + 35, 2, (base_paise * 82) // 100, 500, True, ["Early afternoon", "Push-back seats"]),
        ("Zingbus AC Executive", "ZNG-515", 14.0, base_mins + 20, 1, (base_paise * 90) // 100, 500, True, ["Afternoon departure", "Live GPS"]),
        ("National Travels Volvo AC", "NTL-745", 15.75, base_mins + 20, 1, (base_paise * 95) // 100, 500, True, ["Late afternoon", "AC Sleeper"]),
        ("NueGo Electric AC Seater", "NGO-618", 16.5, base_mins + 15, 1, (base_paise * 80) // 100, 0, True, ["Afternoon EV", "Zero cancel fee"]),
        ("InterCity Express Volvo", "ICE-805", 18.5, base_mins + 40, 2, (base_paise * 105) // 100, 500, True, ["Evening departure", "Clean linen"]),
        ("Orange Tours Volvo B11R", "ORG-422", 20.0, base_mins + 60, 2, (base_paise * 125) // 100, 500, True, ["Single sleeper", "Blanket & water"]),
        ("VRL Volvo AC Sleeper", "VRL-210", 21.5, base_mins + 45, 2, base_paise, 1000, True, ["Volvo 9600", "Lower berth"]),
        ("SRS Multi-Axle AC Sleeper", "SRS-318", 22.25, base_mins + 30, 1, (base_paise * 110) // 100, 1000, True, ["Multi-axle", "Charging port"]),
        ("IntrCity SmartBus AC Seater", "IC-104", 23.25, base_mins, 1, (base_paise * 75) // 100, 1500, False, ["Late night AC", "On-time"]),
        ("KSRTC Airavat Club Class", "KSR-602", 0.5, base_mins + 10, 1, (base_paise * 85) // 100, 500, True, ["Midnight Volvo", "Semi-sleeper"]),
        ("Parveen Travels AC Sleeper", "PRV-640", 2.0, base_mins + 25, 2, (base_paise * 88) // 100, 500, True, ["Post-midnight", "USB charging"]),
    ]
    buses: list[dict[str, Any]] = []
    for name, num, dep_hr, dur, stops, price, fee_bps, refl, hl in specs:
        hh = int(dep_hr)
        mm = int(round((dep_hr - hh) * 60))
        arr_total = dep_hr + (dur / 60.0)
        composite_id = _format_composite_transport_id("BUS", orig_code, dest_code, dep_date_clean, num)
        route_tag = f"{orig_code}:{dest_code}:{dep_date_clean}:{num.strip().upper()}"
        time_info = format_flight_date_fields(
            f"{dep_date_clean}T00:00:00+05:30",
            dep_hour=dep_hr,
            duration_mins=dur,
        )
        buses.append(
            {
                "option_id": composite_id,
                "item_id": composite_id,
                "route_tag": route_tag,
                "category": "BUS",
                "origin": origin,
                "destination": dest,
                "origin_code": orig_code,
                "destination_code": dest_code,
                "operator": name,
                "bus_number": num,
                "departure_hour": dep_hr,
                "time_window": classify_time_window(dep_hr),
                "departure_date": time_info["departure_date"],
                "departure_date_str": time_info["departure_date_str"],
                "departure_time": time_info["departure_time_iso"],
                "arrival_time": time_info["arrival_time"],
                "arrival_hour": round(arr_total % 24.0, 2),
                "arrives_next_day": arr_total >= 24.0,
                "duration_mins": dur,
                "stops": stops,
                "price_paise": _whole_rupee_paise(price),
                "cancel_fee_bps": fee_bps,
                "refundable": refl,
                "title": f"{name} ({hh:02d}:{mm:02d})",
                "highlights": hl,
            }
        )
    return buses


def _build_buses() -> list[dict[str, Any]]:
    base_routes = [
        ("BLR", "GOA", 110_000, 660),
        ("DEL", "JAI", 80_000, 330),
        ("BOM", "COK", 160_000, 960),
        ("HYD", "COORG", 120_000, 690),
        ("BOM", "GOA", 105_000, 600),
        ("DEL", "GOA", 190_000, 1200),
        ("HYD", "GOA", 125_000, 720),
        ("BLR", "JAI", 180_000, 1140),
        ("BOM", "JAI", 145_000, 900),
        ("BLR", "COK", 100_000, 540),
        ("DEL", "COK", 220_000, 1380),
        ("BLR", "BOM", 130_000, 840),
        ("DEL", "BOM", 170_000, 1080),
        ("BLR", "DEL", 210_000, 1320),
        ("HYD", "BLR", 95_000, 540),
        ("HYD", "DEL", 175_000, 1080),
        ("HYD", "BOM", 115_000, 720),
    ]
    buses: list[dict[str, Any]] = []
    for origin, dest, base_paise, base_mins in base_routes:
        buses.extend(_build_buses_for_route(origin, dest, base_paise, base_mins))
        buses.extend(_build_buses_for_route(dest, origin, base_paise, base_mins))
    return buses


def _build_transfers_for_dest(code: str, label: str, base_paise: int) -> list[dict[str, Any]]:
    specs = [
        ("shared_shuttle", 45, int(base_paise * 0.45), 0, 4.2, f"{label} Shared Airport Shuttle", ["Fixed schedule", "Free cancel"]),
        ("sedan", 35, base_paise, 500, 4.6, f"{label} AC Sedan Cab", ["Door-to-door", "4 seats"]),
        ("suv", 35, int(base_paise * 1.55), 500, 4.8, f"{label} Private SUV Transfer", ["6 seats + luggage", "Meet & greet"]),
        ("sedan", 30, int(base_paise * 0.90), 0, 4.5, f"{label} Station & Airport Sedan", ["Free cancel", "AC Sedan"]),
    ]
    transfers: list[dict[str, Any]] = []
    for idx, (ttype, dur, price, fee_bps, rating, title, hl) in enumerate(specs, start=1):
        transfers.append(
            {
                "option_id": f"TRF-{code}-{idx:02d}",
                "category": "TRANSFER",
                "destination": code,
                "transfer_type": ttype,
                "duration_mins": dur,
                "price_paise": _whole_rupee_paise(price),
                "cancel_fee_bps": fee_bps,
                "rating": rating,
                "locality": "Central",
                "title": title,
                "highlights": hl,
            }
        )
    return transfers


def _build_transfers() -> list[dict[str, Any]]:
    dests = [
        ("GOA", "Goa", 95_000),
        ("JAI", "Jaipur", 70_000),
        ("COK", "Kochi", 85_000),
        ("COORG", "Coorg", 110_000),
        ("BLR", "Bengaluru", 90_000),
        ("BOM", "Mumbai", 95_000),
        ("DEL", "Delhi", 85_000),
        ("HYD", "Hyderabad", 80_000),
        ("CJB", "Coimbatore", 75_000),
        ("MAA", "Chennai", 85_000),
        ("CCU", "Kolkata", 85_000),
        ("PNQ", "Pune", 80_000),
        ("AMD", "Ahmedabad", 75_000),
    ]
    transfers: list[dict[str, Any]] = []
    for code, label, base_paise in dests:
        transfers.extend(_build_transfers_for_dest(code, label, base_paise))
    return transfers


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
        ("hostel", f"goSTOPS {label} Central", 4.2, 1.0, int(base_night * 0.38), 500, ["wifi", "veg_breakfast"], ["Private pods", "Cafe lounge"]),
        ("boutique", f"Casa Heritage {label}", 4.5, 1.4, int(base_night * 1.05), 500, ["wifi", "veg_breakfast", "quiet_zone"], ["Local architecture", "Quiet stay"]),
        ("boutique", f"The Banyan Loft {label}", 4.7, 0.8, int(base_night * 1.35), 0, ["wifi", "veg_breakfast", "pool", "free_cancellation"], ["Rooftop pool", "Free cancel"]),
        ("resort", f"Serenity Bay Resort {label}", 4.8, 2.6, int(base_night * 1.85), 500, ["wifi", "veg_breakfast", "pool", "quiet_zone"], ["Garden villas", "Full spa"]),
        ("budget_hotel", f"Lemon Tree {label} Express", 4.3, 1.5, int(base_night * 0.88), 500, ["wifi", "veg_breakfast", "free_cancellation"], ["Business friendly", "Quick check-in"]),
        ("boutique", f"Courtyard Villa {label}", 4.4, 2.2, int(base_night * 1.10), 0, ["wifi", "veg_breakfast", "quiet_zone", "free_cancellation"], ["Peaceful courtyard", "Free cancel"]),
        ("resort", f"Lagoon Retreat {label}", 4.6, 3.1, int(base_night * 1.50), 1000, ["wifi", "veg_breakfast", "quiet_zone"], ["Scenic deck", "Family suites"]),
    ]
    hotels: list[dict[str, Any]] = []
    for idx, (ptype, title, rating, dist, price, fee_bps, amenities, hl) in enumerate(specs, start=1):
        loc, zone = _locality_and_zone_for(code, label, idx - 1)
        hotels.append(
            {
                "option_id": f"HTL-{code}-{idx:02d}",
                "category": "HOTEL",
                "destination": code,
                "property_type": ptype,
                "locality": loc,
                "zone": zone,
                "rating": rating,
                "distance_to_center_km": dist,
                "price_per_night_paise": _whole_rupee_paise(price),
                "pricing_basis": "total_for_all_travelers",
                "cancel_fee_bps": fee_bps,
                "amenities": amenities,
                "title": title,
                "highlights": hl,
            }
        )
    return hotels


def _build_hotels() -> list[dict[str, Any]]:
    """Seed 15 hotels per destination across 12 major Indian cities."""
    dests = [
        ("GOA", "Goa", 300_000),
        ("JAI", "Jaipur", 260_000),
        ("COK", "Kochi", 280_000),
        ("COORG", "Coorg", 320_000),
        ("BLR", "Bengaluru", 310_000),
        ("BOM", "Mumbai", 360_000),
        ("DEL", "Delhi", 330_000),
        ("HYD", "Hyderabad", 290_000),
        ("CJB", "Coimbatore", 240_000),
        ("MAA", "Chennai", 300_000),
        ("CCU", "Kolkata", 280_000),
        ("PNQ", "Pune", 290_000),
        ("AMD", "Ahmedabad", 270_000),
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
        ("nightlife", 20.5, 150, int(base_paise * 0.95), 500, 4.6, f"{label} Nightlife & Live Music Hop", ["Curated venues", "Priority entry"]),
        ("culture", 15.0, 120, int(base_paise * 0.65), 0, 4.5, f"{label} Old Quarter Storytelling Tour", ["Local historian", "Free cancel"]),
        ("adventure", 13.0, 180, int(base_paise * 1.25), 500, 4.7, f"{label} E-Bike & Viewpoint Ride", ["Electric bikes", "Helmet included"]),
        ("food", 17.5, 120, int(base_paise * 0.85), 0, 4.6, f"{label} Spice & Chai Tasting Walk", ["Artisan roasters", "Evening"]),
        ("culture", 10.5, 120, int(base_paise * 0.70), 0, 4.4, f"{label} Museum & Architecture Tour", ["Skip-the-line", "Morning"]),
        ("relaxation", 15.5, 120, int(base_paise * 1.00), 500, 4.5, f"{label} Riverfront Tea & Boat Cruise", ["Afternoon breeze", "Snacks included"]),
        ("culture", 18.5, 90, int(base_paise * 0.90), 1000, 4.6, f"{label} Evening Cultural Performance", ["Reserved seats", "Local artists"]),
    ]
    activities: list[dict[str, Any]] = []
    for idx, (atype, start_hr, dur, price, fee_bps, rating, title, hl) in enumerate(specs, start=1):
        loc, zone = _locality_and_zone_for(code, label, idx - 1)
        start_total_mins = int(round(start_hr * 60)) % (24 * 60)
        end_total_mins = (start_total_mins + dur) % (24 * 60)
        s_hh, s_mm = divmod(start_total_mins, 60)
        e_hh, e_mm = divmod(end_total_mins, 60)
        activities.append(
            {
                "option_id": f"ACT-{code}-{idx:02d}",
                "category": "ACTIVITY",
                "destination": code,
                "activity_type": atype,
                "locality": loc,
                "zone": zone,
                "start_hour": start_hr,
                "start_time": f"{s_hh:02d}:{s_mm:02d}:00",
                "end_time": f"{e_hh:02d}:{e_mm:02d}:00",
                "duration_mins": dur,
                "price_paise": _whole_rupee_paise(price),
                "cancel_fee_bps": fee_bps,
                "rating": rating,
                "title": title,
                "highlights": hl,
            }
        )
    return activities


def _build_activities() -> list[dict[str, Any]]:
    """Seed 15 activities per destination across 12 major Indian cities."""
    dests = [
        ("GOA", "Goa", 120_000),
        ("JAI", "Jaipur", 100_000),
        ("COK", "Kochi", 110_000),
        ("COORG", "Coorg", 130_000),
        ("BLR", "Bengaluru", 115_000),
        ("BOM", "Mumbai", 135_000),
        ("DEL", "Delhi", 110_000),
        ("HYD", "Hyderabad", 105_000),
        ("CJB", "Coimbatore", 95_000),
        ("MAA", "Chennai", 110_000),
        ("CCU", "Kolkata", 105_000),
        ("PNQ", "Pune", 105_000),
        ("AMD", "Ahmedabad", 100_000),
    ]
    activities: list[dict[str, Any]] = []
    for code, label, base_paise in dests:
        activities.extend(_build_activities_for_dest(code, label, base_paise))
    return activities


CATALOG: dict[str, list[dict[str, Any]]] = {
    "FLIGHT": _build_flights(),
    "TRAIN": _build_trains(),
    "BUS": _build_buses(),
    "HOTEL": _build_hotels(),
    "ACTIVITY": _build_activities(),
    "TRANSFER": _build_transfers(),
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


def _apply_departure_date(item: dict[str, Any], departure_date: str) -> dict[str, Any]:
    """Return a copy of a flight dict bound cleanly to the requested departure_date."""
    dep_date_clean = departure_date.split("T", 1)[0]
    origin_iata = str(item["origin_airport_code"])
    dest_iata = str(item["destination_airport_code"])
    fnum = str(item["flight_number"])
    composite_id = _format_flight_item_id(
        origin_iata, dest_iata, fnum, dep_date_clean
    )
    if item["option_id"] == composite_id:
        return dict(item)
    clone = dict(item)
    route_tag = f"{origin_iata}:{dest_iata}:{dep_date_clean}:{fnum.strip().upper()}"
    date_info = format_flight_date_fields(
        f"{dep_date_clean}T00:00:00+05:30",
        dep_hour=float(clone["departure_hour"]),
        duration_mins=int(clone["duration_mins"]),
    )
    meta = dict(clone.get("metadata") or {})
    meta.update(
        {
            "departure_date": date_info["departure_date"],
            "departure_date_str": date_info["departure_date_str"],
            "departure_time": date_info["departure_time_iso"],
            "arrival_time": date_info["arrival_time"],
            "route_tag": route_tag,
            "route_seed": route_tag,
        }
    )
    clone.update(
        {
            "option_id": composite_id,
            "item_id": composite_id,
            "departure_date": date_info["departure_date"],
            "departure_date_str": date_info["departure_date_str"],
            "departure_time": date_info["departure_time_iso"],
            "arrival_time": date_info["arrival_time"],
            "route_tag": route_tag,
            "route_seed": route_tag,
            "metadata": meta,
        }
    )
    return clone


def _matches_flight_route(
    item: dict[str, Any],
    dest_iata_set: set[str],
    orig_iata_set: set[str] | None,
) -> bool:
    """Enforce exact composite match on both origin_airport_code and destination_airport_code."""
    item_orig = item.get("origin_airport_code")
    item_dest = item.get("destination_airport_code")
    if not item_orig or not item_dest:
        return False
    if item_dest not in dest_iata_set:
        return False
    if orig_iata_set is not None and item_orig not in orig_iata_set:
        return False
    return item_orig != item_dest


def get_flights(
    destination: str,
    origin: str | None = None,
    departure_date: str = "2026-12-13",
) -> list[dict[str, Any]]:
    """Return raw flight options strictly matched on origin and destination IATA airport codes."""
    eff_dep_date = (departure_date or "2026-12-13").split("T", 1)[0] or "2026-12-13"
    dest_primary, dest_iata_set = _resolve_iata_targets(destination)
    orig_primary, orig_iata_set = (
        _resolve_iata_targets(origin) if origin else (None, None)
    )
    matches = [
        _apply_departure_date(item, eff_dep_date)
        for item in CATALOG["FLIGHT"]
        if _matches_flight_route(item, dest_iata_set, orig_iata_set)
    ]
    if matches:
        return matches

    eff_orig = orig_primary or "DEL"
    if eff_orig in dest_iata_set or eff_orig == dest_primary:
        eff_orig = "BLR" if "BLR" not in dest_iata_set else "DEL"
    forced_orig_iata = None if eff_orig == "GOA" else (
        next(iter(orig_iata_set)) if (orig_iata_set and len(orig_iata_set) == 1) else eff_orig
    )
    forced_dest_iata = None if dest_primary == "GOA" else (
        next(iter(dest_iata_set)) if len(dest_iata_set) == 1 else dest_primary
    )
    dep_date_clean = eff_dep_date
    base_paise = _whole_rupee_paise(_seed_int(f"flight:{eff_orig}:{dest_primary}", 360_000, 540_000))
    base_mins = _seed_int(f"dur:{eff_orig}:{dest_primary}", 65, 135)
    generated = _build_flights_for_route(
        eff_orig,
        dest_primary,
        base_paise,
        base_mins,
        departure_date=dep_date_clean,
        forced_origin_iata=forced_orig_iata,
        forced_dest_iata=forced_dest_iata,
    )
    return [
        item
        for item in generated
        if _matches_flight_route(item, dest_iata_set, orig_iata_set)
    ]


def get_item(item_id: str) -> dict[str, Any] | None:
    """Resolve a directional flight item_id (FLI:{origin}:{destination}:{date}:{flight_number}).

    Never falls back to an inverted route template (e.g., never maps BOM->BLR back to BLR->BOM).
    """
    raw = item_id.strip()
    if ":" not in raw:
        for item in CATALOG["FLIGHT"]:
            if item["item_id"] == raw or item["option_id"] == raw:
                return dict(item)
        return None

    parts = raw.split(":")
    if len(parts) < 5:
        return None

    prefix = parts[0].upper()
    if prefix == "TRN":
        orig_t = normalize_airport_code(parts[1])
        dest_t = normalize_airport_code(parts[2])
        dep_date_t = parts[3].split("T", 1)[0]
        svc_t = ":".join(parts[4:]).strip().upper()
        for cand in get_trains(dest_t, origin=orig_t, departure_date=dep_date_t):
            if str(cand.get("train_number", "")).strip().upper() == svc_t:
                return dict(cand)
        return None
    if prefix == "BUS":
        orig_b = normalize_airport_code(parts[1])
        dest_b = normalize_airport_code(parts[2])
        dep_date_b = parts[3].split("T", 1)[0]
        svc_b = ":".join(parts[4:]).strip().upper()
        for cand in get_buses(dest_b, origin=orig_b, departure_date=dep_date_b):
            if str(cand.get("bus_number", "")).strip().upper() == svc_b:
                return dict(cand)
        return None
    if prefix != "FLI":
        return None

    origin = normalize_airport_code(parts[1])
    destination = normalize_airport_code(parts[2])
    dep_date = parts[3].split("T", 1)[0]
    flight_number = ":".join(parts[4:]).strip().upper()
    if not origin or not destination or origin == destination:
        return None

    route_tag = f"{origin}:{destination}:{dep_date}:{flight_number}"
    corridor_flights = get_flights(destination, origin=origin, departure_date=dep_date)
    matched: dict[str, Any] | None = None
    for cand in corridor_flights:
        if (
            cand.get("origin_airport_code") == origin
            and cand.get("destination_airport_code") == destination
            and str(cand.get("flight_number", "")).strip().upper() == flight_number
        ):
            matched = dict(cand)
            break

    if matched is None:
        return None

    matched["origin_airport_code"] = origin
    matched["destination_airport_code"] = destination
    matched["route_tag"] = route_tag
    matched["route_seed"] = route_tag
    meta = dict(matched.get("metadata") or {})
    meta["origin_airport_code"] = origin
    meta["destination_airport_code"] = destination
    meta["route_tag"] = route_tag
    meta["route_seed"] = route_tag
    matched["metadata"] = meta
    return matched


_COMPOSITE_FLIGHT_ID_RE = re.compile(
    r"^FLI-([A-Z0-9]{3})-([A-Z0-9]{3})-([A-Z0-9]+)-(\d{8})(?:-(MOR|AFT|EVE))?$"
)


def find_catalog_flight(
    *,
    option_id: str | None = None,
    title: str | None = None,
    destination: str | None = None,
    origin: str | None = None,
    departure_date: str = "2026-12-13",
    price_paise: int | None = None,
    travelers_count: int = 1,
) -> dict[str, Any] | None:
    """Locate a flight item with strict composite directional binding on origin and destination."""
    _, dest_iata_set = _resolve_iata_targets(destination) if destination else (None, None)
    _, orig_iata_set = _resolve_iata_targets(origin) if origin else (None, None)
    dep_date_clean = departure_date.split("T", 1)[0]

    # Parse colon-delimited directional key: FLI:{origin}:{destination}:{date}:{flight_number}
    if option_id and ":" in option_id:
        parts = option_id.strip().split(":")
        if len(parts) >= 5 and parts[0].upper() == "FLI":
            comp_orig = normalize_airport_code(parts[1])
            comp_dest = normalize_airport_code(parts[2])
            if orig_iata_set is not None:
                if comp_orig not in orig_iata_set:
                    return None
                if dest_iata_set is not None and comp_dest not in dest_iata_set:
                    return None
            elif dest_iata_set is not None:
                if comp_dest not in dest_iata_set and comp_orig not in dest_iata_set:
                    return None
            return get_item(option_id)

    # Legacy hyphen directional key support if ever passed
    if option_id:
        comp_match = _COMPOSITE_FLIGHT_ID_RE.match(option_id.strip().upper())
        if comp_match:
            comp_orig, comp_dest, comp_fnum, comp_ymd, _ = comp_match.groups()
            if orig_iata_set is not None:
                if comp_orig not in orig_iata_set:
                    return None
                if dest_iata_set is not None and comp_dest not in dest_iata_set:
                    return None
            elif dest_iata_set is not None:
                if comp_dest not in dest_iata_set and comp_orig not in dest_iata_set:
                    return None
            comp_date = f"{comp_ymd[:4]}-{comp_ymd[4:6]}-{comp_ymd[6:8]}"
            corridor_flights = get_flights(comp_dest, origin=comp_orig, departure_date=comp_date)
            for item in corridor_flights:
                fnum_clean = re.sub(r"[^A-Z0-9]", "", str(item["flight_number"]).upper())
                if fnum_clean == comp_fnum:
                    return dict(item)
            return None

    if destination:
        candidates = get_flights(destination, origin=origin, departure_date=dep_date_clean)
    elif origin:
        candidates = [
            _apply_departure_date(item, dep_date_clean)
            for item in CATALOG["FLIGHT"]
            if item.get("origin_airport_code") in orig_iata_set
        ]
    else:
        candidates = [_apply_departure_date(item, dep_date_clean) for item in CATALOG["FLIGHT"]]

    if option_id:
        for item in candidates:
            if item["option_id"] == option_id or item.get("item_id") == option_id:
                if orig_iata_set is not None and item.get("origin_airport_code") not in orig_iata_set:
                    continue
                if dest_iata_set is not None and item.get("destination_airport_code") not in dest_iata_set:
                    continue
                return dict(item)
    if title:
        title_matches: list[dict[str, Any]] = []
        for item in candidates:
            if item["title"] == title:
                if orig_iata_set is not None and item.get("origin_airport_code") not in orig_iata_set:
                    continue
                if dest_iata_set is not None and item.get("destination_airport_code") not in dest_iata_set:
                    continue
                title_matches.append(dict(item))
        if title_matches:
            if price_paise is not None:
                pax = max(1, int(travelers_count))
                for m in title_matches:
                    if m["price_paise"] == price_paise or m["price_paise"] * pax == price_paise:
                        return m
            return title_matches[0]
    return None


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


def get_trains(
    destination: str,
    origin: str | None = None,
    departure_date: str = "2026-12-13",
) -> list[dict[str, Any]]:
    """Return raw train options for a destination and optional origin (with deterministic fallback)."""
    dep_date_clean = (departure_date or "2026-12-13").split("T", 1)[0] or "2026-12-13"
    dest_norm = _normalize_place(destination)
    orig_norm = _normalize_place(origin) if origin else None
    matches = [
        _apply_transport_departure_date(item, "TRN", "train_number", dep_date_clean)
        for item in CATALOG["TRAIN"]
        if item["destination"] == dest_norm and (orig_norm is None or item["origin"] == orig_norm)
    ]
    if matches:
        return matches

    eff_orig = orig_norm or "DEL"
    if eff_orig == dest_norm:
        eff_orig = "BLR" if dest_norm != "BLR" else "DEL"
    base_paise = _whole_rupee_paise(_seed_int(f"train:{eff_orig}:{dest_norm}", 100_000, 190_000))
    base_mins = _seed_int(f"train_dur:{eff_orig}:{dest_norm}", 240, 720)
    return _build_trains_for_route(
        eff_orig, dest_norm, base_paise, base_mins, departure_date=dep_date_clean
    )


def get_buses(
    destination: str,
    origin: str | None = None,
    departure_date: str = "2026-12-13",
) -> list[dict[str, Any]]:
    """Return raw bus options for a destination and optional origin (with deterministic fallback)."""
    dep_date_clean = (departure_date or "2026-12-13").split("T", 1)[0] or "2026-12-13"
    dest_norm = _normalize_place(destination)
    orig_norm = _normalize_place(origin) if origin else None
    matches = [
        _apply_transport_departure_date(item, "BUS", "bus_number", dep_date_clean)
        for item in CATALOG["BUS"]
        if item["destination"] == dest_norm and (orig_norm is None or item["origin"] == orig_norm)
    ]
    if matches:
        return matches

    eff_orig = orig_norm or "DEL"
    if eff_orig == dest_norm:
        eff_orig = "BLR" if dest_norm != "BLR" else "DEL"
    base_paise = _whole_rupee_paise(_seed_int(f"bus:{eff_orig}:{dest_norm}", 80_000, 160_000))
    base_mins = _seed_int(f"bus_dur:{eff_orig}:{dest_norm}", 300, 840)
    return _build_buses_for_route(
        eff_orig, dest_norm, base_paise, base_mins, departure_date=dep_date_clean
    )


def get_transfers(destination: str) -> list[dict[str, Any]]:
    """Return raw last-mile transfer options for a destination (with deterministic fallback)."""
    dest_norm = _normalize_place(destination)
    matches = [dict(item) for item in CATALOG["TRANSFER"] if item["destination"] == dest_norm]
    if matches:
        return matches

    base_paise = _whole_rupee_paise(_seed_int(f"transfer:{dest_norm}", 65_000, 115_000))
    return _build_transfers_for_dest(dest_norm, _display_label(destination, dest_norm), base_paise)


def get_catalog_options(
    category: str,
    destination: str,
    origin: str | None = None,
    departure_date: str | None = None,
) -> list[dict[str, Any]]:
    """Query raw catalog items by category and route/destination."""
    cat = normalize_category(category)
    dep_date = (departure_date or "2026-12-13").split("T", 1)[0] or "2026-12-13"
    if cat == "FLIGHT":
        return get_flights(destination, origin=origin, departure_date=dep_date)
    if cat == "TRAIN":
        return get_trains(destination, origin=origin, departure_date=dep_date)
    if cat == "BUS":
        return get_buses(destination, origin=origin, departure_date=dep_date)
    if cat == "HOTEL":
        return get_hotels(destination)
    if cat == "ACTIVITY":
        return get_activities(destination)
    if cat == "TRANSFER":
        return get_transfers(destination)
    raise ValueError(f"Unsupported category: {category}")
