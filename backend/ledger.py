"""Append-only paisa ledger engine and Hamilton split allocator."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import aiosqlite

from backend.catalog import normalize_category
from backend.db import begin_immediate

VALID_BUDGET_CATEGORIES = ("FLIGHT", "TRAIN", "BUS", "HOTEL", "ACTIVITY", "TRANSFER")
VALID_PAYMENT_METHODS = ("UPI", "CARD", "NETBANKING")
VALID_PAYMENT_SCENARIOS = ("SUCCESS", "DECLINED_INSUFFICIENT_FUNDS", "TIMEOUT")


def format_rupees_decimal(paise: int) -> str:
    """Format integer paise as a human-readable rupee string (e.g. '35,888.00')."""
    sign = "-" if paise < 0 else ""
    abs_p = abs(int(paise))
    return f"{sign}{abs_p / 100:,.2f}"


class LedgerError(Exception):
    """Base exception for ledger domain errors."""


class BudgetExceededError(LedgerError):
    """Raised when an operation would exceed available trip budget."""

    def __init__(self, message: str, shortfall_paise: int | None = None) -> None:
        super().__init__(message)
        self.shortfall_paise = shortfall_paise


class StaleVersionError(LedgerError):
    """Raised when expected_version does not match trips.itinerary_version."""


class HoldExpiredError(LedgerError):
    """Raised when committing a hold whose hold_expires_at has passed."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency_key is reused for a different operation or target."""


class VerificationError(LedgerError):
    """Raised when trip-scoped traveler verification fails or a raw government ID is supplied."""


_AADHAAR_RE = re.compile(r"^\d{4}[\s\-]?\d{4}[\s\-]?\d{4}$")
_AADHAAR_ANYWHERE_RE = re.compile(r"\b\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b")
_PASSPORT_RE = re.compile(r"^[A-Za-z]{1,2}\d{6,8}$")
_PASSPORT_ANYWHERE_RE = re.compile(r"\b[A-Za-z]{1,2}\d{7,8}\b")
_PAN_RE = re.compile(r"^[A-Za-z]{5}\d{4}[A-Za-z]$")
_PAN_ANYWHERE_RE = re.compile(r"\b[A-Za-z]{5}\d{4}[A-Za-z]\b")
_GOV_ID_KEYWORDS_RE = re.compile(r"(?i)\b(aadhaar|aadhar|passport|pan[_\s-]?card|ssn)\b")
_BLOCKED_TRAVELER_ID_KEYS = {
    "aadhaar",
    "aadhar",
    "aadhaar_number",
    "aadhar_number",
    "passport",
    "passport_no",
    "passport_number",
    "pan",
    "pan_number",
    "ssn",
    "gov_id",
    "govt_id",
    "government_id",
    "national_id",
    "id_number",
    "driving_license",
    "voter_id",
}


def _contains_government_id(text: str) -> bool:
    cleaned = str(text).strip()
    digits_only = re.sub(r"[\s\-]", "", cleaned)
    if _AADHAAR_RE.match(cleaned) or (digits_only.isdigit() and len(digits_only) >= 9):
        return True
    if _PASSPORT_RE.match(cleaned) or _PAN_RE.match(cleaned):
        return True
    if _GOV_ID_KEYWORDS_RE.search(cleaned):
        return True
    return False


def validate_verification_code(code: str) -> str:
    """Validate a short trip-scoped passcode (4-16 chars) and reject raw government IDs."""
    if not isinstance(code, str) or any(ord(ch) < 32 for ch in code):
        raise VerificationError("Verification code must be a single-line string (4-16 characters).")
    cleaned = code.strip()
    if _contains_government_id(cleaned):
        raise VerificationError(
            "Raw government ID numbers (such as Aadhaar or passport numbers) are not permitted; "
            "provide a short trip passcode (4-16 characters)."
        )
    if len(cleaned) < 4 or len(cleaned) > 16:
        raise VerificationError("Verification code must be between 4 and 16 characters.")
    return cleaned


def reject_government_id_fields(obj: Any) -> None:
    """Recursively reject raw government ID keys or Aadhaar/PAN/passport values on traveler payloads."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_norm = str(k).strip().lower()
            if key_norm in _BLOCKED_TRAVELER_ID_KEYS:
                raise VerificationError(
                    "Raw government ID fields (such as Aadhaar or passport numbers) must not be collected or stored."
                )
            if key_norm not in ("traveler_id", "email"):
                reject_government_id_fields(v)
    elif isinstance(obj, list):
        for item in obj:
            reject_government_id_fields(item)
    elif isinstance(obj, str):
        text = obj.strip()
        if (
            _AADHAAR_ANYWHERE_RE.search(text)
            or _PAN_ANYWHERE_RE.search(text)
            or _PASSPORT_ANYWHERE_RE.search(text)
        ):
            raise VerificationError(
                "Raw government ID numbers (such as Aadhaar, PAN, or passport numbers) must not be stored."
            )


def _hash_verification_code(trip_id: str, code_salt: str, cleaned_code: str) -> str:
    return hashlib.sha256(f"{code_salt}:{trip_id}:{cleaned_code}".encode("utf-8")).hexdigest()


async def set_trip_verification_code(
    db: aiosqlite.Connection,
    trip_id: str,
    verification_code: str,
) -> dict[str, Any]:
    """Configure or rotate a salted trip-scoped verification passcode hash for trip_id."""
    cleaned = validate_verification_code(verification_code)
    now_iso = _utc_now().isoformat()
    salt = secrets.token_hex(16)
    digest = _hash_verification_code(trip_id, salt, cleaned)

    async with begin_immediate(db):
        await _fetch_trip(db, trip_id)
        await db.execute(
            """
            INSERT INTO trip_verifications (trip_id, code_salt, code_hash, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(trip_id) DO UPDATE SET
                code_salt = excluded.code_salt,
                code_hash = excluded.code_hash,
                updated_at = excluded.updated_at
            """,
            (trip_id, salt, digest, now_iso),
        )
    return {"trip_id": trip_id, "verification_required": True}


async def verify_trip_code(
    db: aiosqlite.Connection,
    trip_id: str,
    verification_code: str | None = None,
) -> None:
    """Verify trip-scoped passcode against trip_id without leaking secrets or other trips."""
    await _fetch_trip(db, trip_id)
    async with db.execute(
        "SELECT code_salt, code_hash FROM trip_verifications WHERE trip_id = ?",
        (trip_id,),
    ) as cur:
        row = await cur.fetchone()

    if row is None:
        if verification_code is not None:
            if isinstance(verification_code, str) and _contains_government_id(verification_code):
                raise VerificationError(
                    "Raw government ID numbers (such as Aadhaar or passport numbers) are not permitted."
                )
            raise VerificationError(f"Verification code is not valid for trip {trip_id}.")
        return

    if not isinstance(verification_code, str) or not verification_code.strip():
        raise VerificationError(f"Verification code required for trip {trip_id}.")

    cleaned = verification_code.strip()
    if _contains_government_id(cleaned):
        raise VerificationError(
            "Raw government ID numbers (such as Aadhaar or passport numbers) are not permitted; "
            "provide the trip verification passcode."
        )

    expected_hash = _hash_verification_code(trip_id, row["code_salt"], cleaned)
    if not hmac.compare_digest(expected_hash, row["code_hash"]):
        raise VerificationError(f"Invalid verification code for trip {trip_id}.")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _mint_pnr(trip_id: str, item_id: str, category: str) -> str:
    digest = hashlib.sha256(f"{trip_id}:{item_id}".encode("utf-8")).hexdigest()
    code = int(digest[:8], 16) % 10000
    return f"HIPB-{category[:3].upper()}-{code:04d}"


def _format_utc_ics_stamp(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
        return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except Exception:
        return _utc_now().strftime("%Y%m%dT%H%M%SZ")


def _ics_escape_field(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _build_booking_outbox_payload(
    *,
    trip_id: str,
    destination: str,
    booking_id: str,
    category: str,
    title: str,
    price_paise: int,
    start_iso: str,
    end_iso: str,
    pnr: str,
) -> tuple[str, str]:
    """Build deterministic receipt_text and RFC 5545 .ics payload using strict integer paise."""
    amt_int = int(price_paise)
    amt_str = f"₹{format_rupees_decimal(amt_int)}"
    receipt_text = "\n".join(
        [
            f"Trip ID: {trip_id}",
            f"Destination: {destination}",
            f"Booking ID: {booking_id}",
            f"Category: {category}",
            f"Item: {title}",
            f"PNR: {pnr}",
            f"Amount: {amt_str} ({amt_int} paise)",
            f"Window: {start_iso} to {end_iso}",
        ]
    )
    dtstamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
    trigger = "-PT2H" if category in ("FLIGHT", "TRAIN", "BUS", "TRANSFER") else "-PT30M"
    ics_lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Hear It Pick It Book It//SEED 2026//EN",
        "METHOD:PUBLISH",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{trip_id}-{booking_id}@hearitpickitbookit",
        f"DTSTAMP:{dtstamp}",
        f"DTSTART:{_format_utc_ics_stamp(start_iso)}",
        f"DTEND:{_format_utc_ics_stamp(end_iso)}",
        f"SUMMARY:{_ics_escape_field(f'[{category}] {title} (PNR: {pnr})')}",
        f"DESCRIPTION:{_ics_escape_field(f'Trip to {destination} | PNR: {pnr} | Amount: {amt_str}')}",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{_ics_escape_field('Upcoming: ' + title)}",
        f"TRIGGER:{trigger}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return receipt_text, "\r\n".join(ics_lines) + "\r\n"


async def _enqueue_receipt_outbox_in_tx(
    db: aiosqlite.Connection,
    *,
    trip_id: str,
    booking_id: str,
    recipient_email: str,
    receipt_text: str,
    ics_payload: str,
    status: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Idempotently enqueue a receipt_outbox row within an open BEGIN IMMEDIATE transaction."""
    clean_email = str(recipient_email or "").strip()
    if any(ord(ch) < 32 for ch in clean_email):
        raise LedgerError("Invalid recipient_email control characters")

    async with db.execute(
        "SELECT outbox_id, trip_id, booking_id, recipient_email, ics_payload, "
        "receipt_text, status, attempts, created_at, updated_at "
        "FROM receipt_outbox WHERE booking_id = ? AND recipient_email = ?",
        (booking_id, clean_email),
    ) as cur:
        existing = await cur.fetchone()

    if existing is not None:
        if existing["trip_id"] != trip_id:
            raise IdempotencyConflictError("Outbox record belongs to a different trip")
        out = dict(existing)
        out["idempotent_replay"] = True
        return out

    eff_status = status or ("PENDING" if clean_email and "@" in clean_email else "RENDERED_IN_SESSION")
    eff_now = now_iso or _utc_now().isoformat()
    digest = hashlib.sha256(f"{trip_id}:{booking_id}:{clean_email}".encode("utf-8")).hexdigest()[:12].upper()
    outbox_id = f"OUT-{digest}"

    await db.execute(
        "INSERT INTO receipt_outbox "
        "(outbox_id, trip_id, booking_id, recipient_email, ics_payload, receipt_text, status, attempts, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (
            outbox_id,
            trip_id,
            booking_id,
            clean_email,
            ics_payload,
            receipt_text,
            eff_status,
            eff_now,
            eff_now,
        ),
    )
    async with db.execute(
        "SELECT outbox_id, trip_id, booking_id, recipient_email, ics_payload, "
        "receipt_text, status, attempts, created_at, updated_at "
        "FROM receipt_outbox WHERE outbox_id = ? AND trip_id = ?",
        (outbox_id, trip_id),
    ) as cur:
        row = await cur.fetchone()
    return dict(row)


async def enqueue_receipt_outbox(
    db: aiosqlite.Connection,
    *,
    trip_id: str,
    booking_id: str,
    recipient_email: str,
    receipt_text: str,
    ics_payload: str,
    status: str | None = None,
) -> dict[str, Any]:
    """Safely enqueue a trip-scoped receipt_outbox record inside BEGIN IMMEDIATE."""
    async with begin_immediate(db):
        await _fetch_trip(db, trip_id)
        await _fetch_item(db, trip_id, booking_id)
        return await _enqueue_receipt_outbox_in_tx(
            db,
            trip_id=trip_id,
            booking_id=booking_id,
            recipient_email=recipient_email,
            receipt_text=receipt_text,
            ics_payload=ics_payload,
            status=status,
        )


async def _fetch_trip(db: aiosqlite.Connection, trip_id: str) -> dict[str, Any]:
    if not isinstance(trip_id, str) or not trip_id.strip():
        raise LedgerError("trip_id must be a non-empty string")
    async with db.execute(
        "SELECT trip_id, destination, budget_paise, itinerary_version, created_at "
        "FROM trips WHERE trip_id = ?",
        (trip_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise LedgerError(f"Trip not found: {trip_id}")
    return dict(row)


async def _fetch_item(db: aiosqlite.Connection, trip_id: str, item_id: str) -> dict[str, Any]:
    if not isinstance(trip_id, str) or not trip_id.strip():
        raise LedgerError("trip_id must be a non-empty string")
    if not isinstance(item_id, str) or not item_id.strip():
        raise LedgerError("item_id must be a non-empty string")
    async with db.execute(
        "SELECT item_id, trip_id, category, title, status, price_paise, "
        "cancel_fee_bps, start_iso, end_iso, pnr, hold_expires_at, metadata_json "
        "FROM itinerary_items WHERE item_id = ? AND trip_id = ?",
        (item_id, trip_id),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise LedgerError(f"Item {item_id} not found for trip {trip_id}")
    data = dict(row)
    data["price_rupees"] = format_rupees_decimal(int(data["price_paise"]))
    data["metadata"] = json.loads(data.get("metadata_json") or "{}")
    return data


async def _check_idempotency(
    db: aiosqlite.Connection,
    keys: tuple[str, ...],
    expected_trip_id: str,
    expected_item_id: str | None,
    expected_types: tuple[str, ...],
) -> bool:
    """Return True if all keys already exist for the exact same operation; raise on conflict."""
    placeholders = ",".join("?" for _ in keys)
    async with db.execute(
        f"SELECT trip_id, item_id, entry_type FROM ledger_entries "
        f"WHERE idempotency_key IN ({placeholders})",
        keys,
    ) as cursor:
        rows = await cursor.fetchall()

    if not rows:
        return False

    if len(rows) != len(keys):
        raise IdempotencyConflictError("Idempotency key partially matches an existing operation")

    for row in rows:
        if (
            row["trip_id"] != expected_trip_id
            or row["item_id"] != expected_item_id
            or row["entry_type"] not in expected_types
        ):
            raise IdempotencyConflictError(
                "Idempotency key reused for a different trip, item, or operation"
            )
    return True


async def get_ledger_summary(db: aiosqlite.Connection, trip_id: str) -> dict[str, Any]:
    """Compute trip budget, holds, commitments, fees, and availability from ledger_entries."""
    await _fetch_trip(db, trip_id)

    async with db.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN entry_type IN ('BUDGET_INIT', 'BUDGET_ADJUST') THEN amount_paise ELSE 0 END), 0) AS budget_paise,
            COALESCE(SUM(CASE WHEN entry_type = 'HOLD' THEN amount_paise ELSE 0 END), 0) AS total_holds_paise,
            COALESCE(SUM(CASE WHEN entry_type = 'HOLD_RELEASE' THEN amount_paise ELSE 0 END), 0) AS total_hold_releases_paise,
            COALESCE(SUM(CASE WHEN entry_type IN ('BOOK_DEBIT', 'MODIFY_DEBIT', 'CANCEL_FEE') THEN amount_paise ELSE 0 END), 0) AS gross_debits_paise,
            COALESCE(SUM(CASE WHEN entry_type IN ('MODIFY_REFUND', 'CANCEL_REFUND') THEN amount_paise ELSE 0 END), 0) AS total_refunds_paise,
            COALESCE(SUM(CASE WHEN entry_type = 'CANCEL_FEE' THEN amount_paise ELSE 0 END), 0) AS total_fees_paise
        FROM ledger_entries
        WHERE trip_id = ?
        """,
        (trip_id,),
    ) as cursor:
        row = await cursor.fetchone()

    budget_paise = int(row["budget_paise"])
    active_holds_paise = int(row["total_holds_paise"]) - int(row["total_hold_releases_paise"])
    net_committed_paise = int(row["gross_debits_paise"]) - int(row["total_refunds_paise"])
    total_fees_paise = int(row["total_fees_paise"])
    available_paise = budget_paise - net_committed_paise - active_holds_paise

    assert active_holds_paise >= 0, f"active_holds_paise invariant violated: {active_holds_paise}"
    assert available_paise >= 0, f"available_paise invariant violated: {available_paise}"
    assert budget_paise == net_committed_paise + active_holds_paise + available_paise, (
        "ledger conservation invariant violated"
    )

    return {
        "trip_id": trip_id,
        "budget_paise": budget_paise,
        "budget_rupees": format_rupees_decimal(budget_paise),
        "active_holds_paise": active_holds_paise,
        "active_holds_rupees": format_rupees_decimal(active_holds_paise),
        "net_committed_paise": net_committed_paise,
        "net_committed_rupees": format_rupees_decimal(net_committed_paise),
        "total_fees_paise": total_fees_paise,
        "total_fees_rupees": format_rupees_decimal(total_fees_paise),
        "available_paise": available_paise,
        "available_rupees": format_rupees_decimal(available_paise),
    }


async def get_category_budgets(db: aiosqlite.Connection, trip_id: str) -> dict[str, int]:
    """Return optional per-category max budget caps in integer paise."""
    await _fetch_trip(db, trip_id)
    async with db.execute(
        "SELECT category, max_budget_paise FROM category_budgets WHERE trip_id = ?",
        (trip_id,),
    ) as cur:
        rows = await cur.fetchall()
    return {r["category"]: int(r["max_budget_paise"]) for r in rows}


async def set_category_budgets(
    db: aiosqlite.Connection,
    trip_id: str,
    category_budgets_rupees: dict[str, float | int],
) -> dict[str, Any]:
    """Persist per-category budget caps (given in rupees) for a trip."""
    await _fetch_trip(db, trip_id)
    if not category_budgets_rupees:
        raise LedgerError("category_budgets_rupees must not be empty")

    normalized_paise: dict[str, int] = {}
    for raw_cat, raw_rupees in category_budgets_rupees.items():
        cat = normalize_category(str(raw_cat))
        if cat not in VALID_BUDGET_CATEGORIES:
            raise LedgerError(
                f"Invalid category {raw_cat!r}. Expected one of {', '.join(VALID_BUDGET_CATEGORIES)}."
            )
        paise_val = int((Decimal(str(raw_rupees)) * 100).to_integral_value())
        if paise_val < 0:
            raise LedgerError(f"Budget for {cat} must be non-negative")
        normalized_paise[cat] = paise_val

    async with begin_immediate(db):
        for cat, max_paise in normalized_paise.items():
            await db.execute(
                """
                INSERT INTO category_budgets (trip_id, category, max_budget_paise)
                VALUES (?, ?, ?)
                ON CONFLICT(trip_id, category) DO UPDATE SET
                    max_budget_paise = excluded.max_budget_paise
                """,
                (trip_id, cat, max_paise),
            )

    persisted = await get_category_budgets(db, trip_id)
    return {
        "trip_id": trip_id,
        "category_budgets_paise": persisted,
        "category_budgets_rupees": {
            cat: format_rupees_decimal(val) for cat, val in persisted.items()
        },
    }


async def create_trip(
    db: aiosqlite.Connection,
    trip_id: str,
    destination: str,
    budget_paise: int,
    idempotency_key: str,
    verification_code: str | None = None,
) -> dict[str, Any]:
    """Create a new trip and record its initial BUDGET_INIT ledger entry."""
    if not isinstance(trip_id, str) or not trip_id.strip():
        raise LedgerError("trip_id must be a non-empty string")
    if not isinstance(destination, str) or not destination.strip():
        raise LedgerError("destination must be a non-empty string")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LedgerError("idempotency_key must be a non-empty string")
    if budget_paise < 0:
        raise LedgerError("budget_paise must be non-negative")

    cleaned_code = validate_verification_code(verification_code) if verification_code is not None else None
    now_iso = _utc_now().isoformat()
    async with begin_immediate(db):
        async with db.execute(
            "SELECT budget_paise FROM trips WHERE trip_id = ?",
            (trip_id,),
        ) as cur:
            existing_trip = await cur.fetchone()

        if existing_trip is not None:
            async with db.execute(
                "SELECT 1 FROM trip_verifications WHERE trip_id = ?",
                (trip_id,),
            ) as cur:
                has_existing_verif = await cur.fetchone() is not None
            if has_existing_verif or verification_code is not None:
                await verify_trip_code(db, trip_id, verification_code)

        if existing_trip is not None and int(existing_trip["budget_paise"]) != budget_paise:
            async with db.execute(
                "SELECT COUNT(*) AS cnt FROM itinerary_items WHERE trip_id = ?",
                (trip_id,),
            ) as cur:
                item_count = int((await cur.fetchone())["cnt"])
            if item_count == 0:
                current_budget = int(existing_trip["budget_paise"])
                if budget_paise < current_budget:
                    raise LedgerError(
                        "Cannot decrease budget below initialized amount in append-only ledger"
                    )
                delta_paise = budget_paise - current_budget
                await db.execute(
                    "UPDATE trips SET budget_paise = ? WHERE trip_id = ?",
                    (budget_paise, trip_id),
                )
                adjust_key = f"{idempotency_key}:BUDGET_ADJUST:{budget_paise}"
                await db.execute(
                    "INSERT INTO ledger_entries "
                    "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                    "VALUES (?, NULL, ?, 'BUDGET_ADJUST', ?, 'Pre-booking budget correction', ?)",
                    (trip_id, adjust_key, delta_paise, now_iso),
                )
        else:
            already_exists = await _check_idempotency(
                db,
                (idempotency_key,),
                expected_trip_id=trip_id,
                expected_item_id=None,
                expected_types=("BUDGET_INIT",),
            )
            if not already_exists:
                await db.execute(
                    "INSERT INTO trips (trip_id, destination, budget_paise, itinerary_version, created_at) "
                    "VALUES (?, ?, ?, 1, ?)",
                    (trip_id, destination, budget_paise, now_iso),
                )
                await db.execute(
                    "INSERT INTO ledger_entries "
                    "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                    "VALUES (?, NULL, ?, 'BUDGET_INIT', ?, 'Initial trip budget', ?)",
                    (trip_id, idempotency_key, budget_paise, now_iso),
                )
                if cleaned_code is not None:
                    salt = secrets.token_hex(16)
                    digest = _hash_verification_code(trip_id, salt, cleaned_code)
                    await db.execute(
                        "INSERT INTO trip_verifications (trip_id, code_salt, code_hash, updated_at) "
                        "VALUES (?, ?, ?, ?)",
                        (trip_id, salt, digest, now_iso),
                    )

    trip = await _fetch_trip(db, trip_id)
    summary = await get_ledger_summary(db, trip_id)
    async with db.execute(
        "SELECT 1 FROM trip_verifications WHERE trip_id = ?",
        (trip_id,),
    ) as cur:
        verif_row = await cur.fetchone()
    return {**trip, "ledger": summary, "verification_required": verif_row is not None}


async def hold_item(
    db: aiosqlite.Connection,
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
    metadata: dict[str, Any] | None = None,
    verification_code: str | None = None,
) -> dict[str, Any]:
    """Place a temporary hold on an itinerary item if budget and version allow."""
    if not isinstance(trip_id, str) or not trip_id.strip():
        raise LedgerError("trip_id must be a non-empty string")
    if not isinstance(item_id, str) or not item_id.strip():
        raise LedgerError("item_id must be a non-empty string")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LedgerError("idempotency_key must be a non-empty string")
    if price_paise < 0:
        raise LedgerError("price_paise must be non-negative")

    now_dt = _utc_now()
    now_iso = now_dt.isoformat()
    expires_iso = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()
    idempotent_replay = False

    async with begin_immediate(db):
        trip = await _fetch_trip(db, trip_id)
        await verify_trip_code(db, trip_id, verification_code)
        already_exists = await _check_idempotency(
            db,
            (idempotency_key,),
            expected_trip_id=trip_id,
            expected_item_id=item_id,
            expected_types=("HOLD",),
        )
        if not already_exists:
            async with db.execute(
                "SELECT trip_id FROM itinerary_items WHERE item_id = ?",
                (item_id,),
            ) as cur:
                owner_row = await cur.fetchone()
            if owner_row is not None and owner_row["trip_id"] != trip_id:
                raise LedgerError(
                    "Item ID is already associated with another trip; choose a distinct item_id."
                )
            async with db.execute(
                "SELECT item_id, title, status, price_paise, hold_expires_at "
                "FROM itinerary_items WHERE item_id = ? AND trip_id = ?",
                (item_id, trip_id),
            ) as cur:
                existing_item = await cur.fetchone()

            if existing_item is not None:
                is_active_hold = (
                    existing_item["status"] == "HELD"
                    and existing_item["hold_expires_at"] is not None
                    and now_dt < datetime.fromisoformat(existing_item["hold_expires_at"])
                )
                is_confirmed = existing_item["status"] == "CONFIRMED"
                if (
                    (is_active_hold or is_confirmed)
                    and existing_item["title"] == title
                    and int(existing_item["price_paise"]) == price_paise
                ):
                    idempotent_replay = True

            if not idempotent_replay:
                if trip["itinerary_version"] != expected_version:
                    raise StaleVersionError(
                        f"Expected version {expected_version}, current is {trip['itinerary_version']}"
                    )

                summary = await get_ledger_summary(db, trip_id)
                if price_paise > summary["available_paise"]:
                    raise BudgetExceededError(
                        f"Item price {price_paise} exceeds available {summary['available_paise']}"
                    )

                if category == "HOTEL":
                    s_dt = datetime.fromisoformat(start_iso)
                    if (s_dt.hour, s_dt.minute, s_dt.second) in ((0, 0, 0), (23, 59, 0)):
                        start_iso = s_dt.replace(hour=14, minute=0, second=0, microsecond=0).isoformat()
                    e_dt = datetime.fromisoformat(end_iso)
                    if (e_dt.hour, e_dt.minute, e_dt.second) in ((0, 0, 0), (23, 59, 0)):
                        end_iso = e_dt.replace(hour=11, minute=0, second=0, microsecond=0).isoformat()

                    async with db.execute(
                        "SELECT end_iso FROM itinerary_items "
                        "WHERE trip_id = ? AND category IN ('FLIGHT', 'TRAIN', 'BUS') "
                        "AND status IN ('CONFIRMED', 'HELD') ORDER BY end_iso DESC",
                        (trip_id,),
                    ) as cur:
                        transit_rows = await cur.fetchall()
                    hotel_start_dt = datetime.fromisoformat(start_iso)
                    for trow in transit_rows:
                        t_end = datetime.fromisoformat(trow["end_iso"])
                        if t_end.date() == hotel_start_dt.date() and (t_end.hour, t_end.minute, t_end.second) > (14, 0, 0):
                            start_iso = trow["end_iso"]
                            break

                metadata_json = json.dumps(metadata, sort_keys=True) if metadata else "{}"
                await db.execute(
                    "INSERT INTO itinerary_items "
                    "(item_id, trip_id, category, title, status, price_paise, cancel_fee_bps, "
                    "start_iso, end_iso, pnr, hold_expires_at, metadata_json) "
                    "VALUES (?, ?, ?, ?, 'HELD', ?, ?, ?, ?, NULL, ?, ?)",
                    (
                        item_id,
                        trip_id,
                        category,
                        title,
                        price_paise,
                        cancel_fee_bps,
                        start_iso,
                        end_iso,
                        expires_iso,
                        metadata_json,
                    ),
                )
                await db.execute(
                    "INSERT INTO ledger_entries "
                    "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                    "VALUES (?, ?, ?, 'HOLD', ?, ?, ?)",
                    (trip_id, item_id, idempotency_key, price_paise, f"Hold {title}", now_iso),
                )
                await db.execute(
                    "UPDATE trips SET itinerary_version = itinerary_version + 1 WHERE trip_id = ?",
                    (trip_id,),
                )

    item = await _fetch_item(db, trip_id, item_id)
    trip = await _fetch_trip(db, trip_id)
    summary = await get_ledger_summary(db, trip_id)
    result = {"item": item, "itinerary_version": trip["itinerary_version"], "ledger": summary}
    if idempotent_replay:
        result["idempotent_replay"] = True
    return result


async def commit_hold(
    db: aiosqlite.Connection,
    trip_id: str,
    item_id: str,
    idempotency_key: str,
    expected_version: int,
    verification_code: str | None = None,
    recipient_email: str | None = None,
) -> dict[str, Any]:
    """Confirm a HELD item, minting a deterministic PNR, posting ledger entries, and enqueuing receipt_outbox."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LedgerError("idempotency_key must be a non-empty string")
    if recipient_email is not None and (
        not isinstance(recipient_email, str) or any(ord(ch) < 32 for ch in recipient_email)
    ):
        raise LedgerError("recipient_email must be a valid single-line string")
    release_key = f"{idempotency_key}:HOLD_RELEASE"
    debit_key = f"{idempotency_key}:BOOK_DEBIT"
    now_dt = _utc_now()
    now_iso = now_dt.isoformat()

    expired_error: HoldExpiredError | None = None
    payment_required_result: dict[str, Any] | None = None
    outbox_row: dict[str, Any] | None = None
    idempotent_replay = False

    async with begin_immediate(db):
        trip = await _fetch_trip(db, trip_id)
        item = await _fetch_item(db, trip_id, item_id)
        await verify_trip_code(db, trip_id, verification_code)

        if item["status"] == "CONFIRMED":
            idempotent_replay = True
        else:
            already_exists = await _check_idempotency(
                db,
                (release_key, debit_key),
                expected_trip_id=trip_id,
                expected_item_id=item_id,
                expected_types=("HOLD_RELEASE", "BOOK_DEBIT"),
            )
            if already_exists:
                idempotent_replay = True
            else:
                if trip["itinerary_version"] != expected_version:
                    raise StaleVersionError(
                        f"Expected version {expected_version}, current is {trip['itinerary_version']}"
                    )

                if item["status"] != "HELD":
                    raise LedgerError(
                        f"Cannot commit item {item_id} with status {item['status']}"
                    )

                expires_at = item["hold_expires_at"]
                if expires_at is None or now_dt >= datetime.fromisoformat(expires_at):
                    await db.execute(
                        "UPDATE itinerary_items SET status = 'EXPIRED' WHERE item_id = ? AND trip_id = ?",
                        (item_id, trip_id),
                    )
                    await db.execute(
                        "INSERT INTO ledger_entries "
                        "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                        "VALUES (?, ?, ?, 'HOLD_RELEASE', ?, ?, ?)",
                        (
                            trip_id,
                            item_id,
                            f"{idempotency_key}:EXPIRED_RELEASE",
                            item["price_paise"],
                            f"Expired hold release for {item_id}",
                            now_iso,
                        ),
                    )
                    expired_error = HoldExpiredError(
                        f"Hold for item {item_id} expired at {expires_at}"
                    )
                else:
                    async with db.execute(
                        "SELECT payment_id, amount_paise FROM payments "
                        "WHERE hold_id = ? AND trip_id = ? AND status = 'SUCCEEDED' "
                        "ORDER BY created_at DESC LIMIT 1",
                        (item_id, trip_id),
                    ) as cur:
                        pay_row = await cur.fetchone()
                    if pay_row is None or int(pay_row["amount_paise"]) != int(item["price_paise"]):
                        payment_required_result = {
                            "success": False,
                            "error": "PAYMENT_NOT_AUTHORIZED",
                            "message": (
                                "Cannot commit booking without an authorized payment. "
                                "Call initiate_payment, complete payment on the checkout page, "
                                "and verify with check_payment_status before commit_hold."
                            ),
                        }
                    else:
                        pnr = _mint_pnr(trip_id, item_id, item["category"])
                        await db.execute(
                            "UPDATE itinerary_items SET status = 'CONFIRMED', pnr = ? WHERE item_id = ? AND trip_id = ?",
                            (pnr, item_id, trip_id),
                        )
                        await db.execute(
                            "INSERT INTO ledger_entries "
                            "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                            "VALUES (?, ?, ?, 'HOLD_RELEASE', ?, ?, ?)",
                            (
                                trip_id,
                                item_id,
                                release_key,
                                item["price_paise"],
                                f"Release hold for {item_id}",
                                now_iso,
                            ),
                        )
                        await db.execute(
                            "INSERT INTO ledger_entries "
                            "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                            "VALUES (?, ?, ?, 'BOOK_DEBIT', ?, ?, ?)",
                            (
                                trip_id,
                                item_id,
                                debit_key,
                                item["price_paise"],
                                f"Confirm booking {pnr}",
                                now_iso,
                            ),
                        )
                        await db.execute(
                            "UPDATE trips SET itinerary_version = itinerary_version + 1 WHERE trip_id = ?",
                            (trip_id,),
                        )
                        eff_email = recipient_email.strip() if recipient_email else ""
                        if not eff_email:
                            async with db.execute(
                                "SELECT email FROM travelers WHERE trip_id = ? ORDER BY rowid ASC LIMIT 1",
                                (trip_id,),
                            ) as cur:
                                trav_row = await cur.fetchone()
                            if trav_row is not None and trav_row["email"]:
                                eff_email = str(trav_row["email"]).strip()
                        receipt_text, ics_payload = _build_booking_outbox_payload(
                            trip_id=trip_id,
                            destination=trip["destination"],
                            booking_id=item_id,
                            category=item["category"],
                            title=item["title"],
                            price_paise=int(item["price_paise"]),
                            start_iso=item["start_iso"],
                            end_iso=item["end_iso"],
                            pnr=pnr,
                        )
                        outbox_row = await _enqueue_receipt_outbox_in_tx(
                            db,
                            trip_id=trip_id,
                            booking_id=item_id,
                            recipient_email=eff_email,
                            receipt_text=receipt_text,
                            ics_payload=ics_payload,
                            status="PENDING" if eff_email and "@" in eff_email else "RENDERED_IN_SESSION",
                            now_iso=now_iso,
                        )

    if expired_error is not None:
        raise expired_error
    if payment_required_result is not None:
        return payment_required_result

    item = await _fetch_item(db, trip_id, item_id)
    trip = await _fetch_trip(db, trip_id)
    summary = await get_ledger_summary(db, trip_id)
    if outbox_row is None:
        async with db.execute(
            "SELECT outbox_id, trip_id, booking_id, recipient_email, ics_payload, "
            "receipt_text, status, attempts, created_at, updated_at "
            "FROM receipt_outbox WHERE trip_id = ? AND booking_id = ? "
            "ORDER BY created_at ASC, outbox_id ASC LIMIT 1",
            (trip_id, item_id),
        ) as cur:
            existing_outbox = await cur.fetchone()
        if existing_outbox is not None:
            outbox_row = dict(existing_outbox)
    result: dict[str, Any] = {
        "item": item,
        "itinerary_version": trip["itinerary_version"],
        "ledger": summary,
    }
    if outbox_row is not None:
        result["receipt_outbox"] = outbox_row
        result["rendered_receipt"] = outbox_row["receipt_text"]
        result["ics_calendar"] = outbox_row["ics_payload"]
    if idempotent_replay:
        result["idempotent_replay"] = True
    return result


async def cancel_item(
    db: aiosqlite.Connection,
    trip_id: str,
    item_id: str,
    idempotency_key: str,
    expected_version: int,
    verification_code: str | None = None,
) -> dict[str, Any]:
    """Cancel a CONFIRMED or MODIFIED item, posting paired CANCEL_REFUND and CANCEL_FEE entries."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LedgerError("idempotency_key must be a non-empty string")
    refund_key = f"{idempotency_key}:CANCEL_REFUND"
    fee_key = f"{idempotency_key}:CANCEL_FEE"
    now_iso = _utc_now().isoformat()

    async with begin_immediate(db):
        trip = await _fetch_trip(db, trip_id)
        item = await _fetch_item(db, trip_id, item_id)
        await verify_trip_code(db, trip_id, verification_code)
        already_exists = await _check_idempotency(
            db,
            (refund_key, fee_key),
            expected_trip_id=trip_id,
            expected_item_id=item_id,
            expected_types=("CANCEL_REFUND", "CANCEL_FEE"),
        )
        if not already_exists:
            if trip["itinerary_version"] != expected_version:
                raise StaleVersionError(
                    f"Expected version {expected_version}, current is {trip['itinerary_version']}"
                )

            if item["status"] not in ("CONFIRMED", "MODIFIED"):
                raise LedgerError(
                    f"Cannot cancel item {item_id} with status {item['status']}"
                )

            price_paise = int(item["price_paise"])
            cancel_fee_bps = int(item["cancel_fee_bps"])
            fee_paise = (price_paise * cancel_fee_bps + 5000) // 10000

            await db.execute(
                "UPDATE itinerary_items SET status = 'CANCELLED' WHERE item_id = ? AND trip_id = ?",
                (item_id, trip_id),
            )
            await db.execute(
                "INSERT INTO ledger_entries "
                "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                "VALUES (?, ?, ?, 'CANCEL_REFUND', ?, ?, ?)",
                (
                    trip_id,
                    item_id,
                    refund_key,
                    price_paise,
                    f"Full refund on cancel of {item_id}",
                    now_iso,
                ),
            )
            await db.execute(
                "INSERT INTO ledger_entries "
                "(trip_id, item_id, idempotency_key, entry_type, amount_paise, note, created_at) "
                "VALUES (?, ?, ?, 'CANCEL_FEE', ?, ?, ?)",
                (
                    trip_id,
                    item_id,
                    fee_key,
                    fee_paise,
                    f"Cancellation fee ({cancel_fee_bps} bps) for {item_id}",
                    now_iso,
                ),
            )
            await db.execute(
                "UPDATE trips SET itinerary_version = itinerary_version + 1 WHERE trip_id = ?",
                (trip_id,),
            )

    item = await _fetch_item(db, trip_id, item_id)
    trip = await _fetch_trip(db, trip_id)
    summary = await get_ledger_summary(db, trip_id)
    return {"item": item, "itinerary_version": trip["itinerary_version"], "ledger": summary}


def hamilton_split(total_paise: int, weights: dict[str, int]) -> dict[str, int]:
    """Allocate total_paise across travelers using Largest-Remainder (Hamilton) method."""
    if total_paise < 0:
        raise ValueError("total_paise must be non-negative")
    if not weights:
        raise ValueError("weights must not be empty")
    if any(w < 0 for w in weights.values()):
        raise ValueError("weights must be non-negative")

    total_weight = sum(weights.values())
    if total_weight <= 0:
        raise ValueError("sum of weights must be positive")

    result: dict[str, int] = {}
    remainders: dict[str, int] = {}

    for traveler_id, weight in weights.items():
        numerator = total_paise * weight
        result[traveler_id] = numerator // total_weight
        remainders[traveler_id] = numerator % total_weight

    leftover = total_paise - sum(result.values())
    ordered_ids = sorted(weights.keys(), key=lambda tid: (-remainders[tid], tid))
    for tid in ordered_ids[:leftover]:
        result[tid] += 1

    assert sum(result.values()) == total_paise
    return result


async def _validate_hold_for_payment(
    db: aiosqlite.Connection,
    trip_id: str,
    hold_id: str,
) -> tuple[dict[str, Any] | None, int | None, Any]:
    """Validate active HELD item, TTL, trip budget, and personal caps inside BEGIN IMMEDIATE."""
    if not isinstance(hold_id, str) or not hold_id.strip():
        return (
            {
                "success": False,
                "error": "HOLD_NOT_FOUND",
                "message": "hold_id must be a non-empty string.",
            },
            None,
            None,
        )

    async with db.execute(
        "SELECT item_id, trip_id, category, title, status, price_paise, hold_expires_at "
        "FROM itinerary_items WHERE item_id = ? AND trip_id = ?",
        (hold_id, trip_id),
    ) as cur:
        item_row = await cur.fetchone()

    if item_row is None:
        return (
            {
                "success": False,
                "error": "HOLD_NOT_FOUND",
                "message": f"Hold {hold_id} not found for trip {trip_id}.",
            },
            None,
            None,
        )
    if item_row["status"] != "HELD":
        return (
            {
                "success": False,
                "error": "HOLD_NOT_ACTIVE",
                "message": f"Hold {hold_id} has status {item_row['status']} and cannot be paid.",
            },
            None,
            None,
        )

    expires_at = item_row["hold_expires_at"]
    if expires_at is None or _utc_now() >= datetime.fromisoformat(expires_at):
        return (
            {
                "success": False,
                "error": "HOLD_EXPIRED",
                "message": f"Hold {hold_id} has expired. Place a new hold first.",
            },
            None,
            None,
        )

    amount_paise = int(item_row["price_paise"])
    summary = await get_ledger_summary(db, trip_id)
    if summary["available_paise"] < 0 or amount_paise > int(summary["budget_paise"]):
        return (
            {
                "success": False,
                "error": "BUDGET_EXCEEDED",
                "message": "Held item price violates trip budget limits.",
            },
            None,
            None,
        )

    async with db.execute(
        "SELECT t.traveler_id, t.max_personal_budget_paise "
        "FROM item_participants ip "
        "JOIN travelers t ON t.traveler_id = ip.traveler_id "
        "WHERE ip.item_id = ? AND t.trip_id = ?",
        (hold_id, trip_id),
    ) as cur:
        participant_rows = await cur.fetchall()
    if not participant_rows:
        async with db.execute(
            "SELECT traveler_id, max_personal_budget_paise FROM travelers WHERE trip_id = ?",
            (trip_id,),
        ) as cur:
            participant_rows = await cur.fetchall()

    if participant_rows and all(
        r["max_personal_budget_paise"] is not None for r in participant_rows
    ):
        combined_caps = sum(int(r["max_personal_budget_paise"]) for r in participant_rows)
        if amount_paise > combined_caps:
            return (
                {
                    "success": False,
                    "error": "PERSONAL_CAP_EXCEEDED",
                    "message": "Held item price exceeds participating travelers' personal budget caps.",
                },
                None,
                None,
            )

    return None, amount_paise, item_row


async def simulate_payment(
    db: aiosqlite.Connection,
    trip_id: str,
    hold_id: str,
    payment_method: str = "UPI",
    scenario: str = "SUCCESS",
    idempotency_key: str | None = None,
    verification_code: str | None = None,
) -> dict[str, Any]:
    """Simulate an integer-paise payment authorization for an active trip hold inside BEGIN IMMEDIATE."""
    if not isinstance(trip_id, str) or not trip_id.strip():
        return {"success": False, "error": "TRIP_NOT_FOUND", "message": "trip_id must be non-empty."}

    if idempotency_key is not None and (
        not isinstance(idempotency_key, str) or not idempotency_key.strip()
    ):
        raise LedgerError("idempotency_key must be a non-empty string when provided")

    clean_key = idempotency_key.strip() if idempotency_key is not None else None
    method_norm = str(payment_method).strip().upper()
    scenario_norm = str(scenario).strip().upper()
    now_iso = _utc_now().isoformat()

    async with begin_immediate(db):
        async with db.execute(
            "SELECT trip_id, destination, budget_paise FROM trips WHERE trip_id = ?",
            (trip_id,),
        ) as cur:
            trip_row = await cur.fetchone()
        if trip_row is None:
            return {"success": False, "error": "TRIP_NOT_FOUND", "message": f"Trip not found: {trip_id}"}

        await verify_trip_code(db, trip_id, verification_code)

        if clean_key is not None:
            async with db.execute(
                "SELECT payment_id, trip_id, hold_id, amount_paise, payment_method, status, idempotency_key, created_at "
                "FROM payments WHERE idempotency_key = ?",
                (clean_key,),
            ) as cur:
                existing_pay = await cur.fetchone()
            if existing_pay is not None:
                if existing_pay["trip_id"] != trip_id or existing_pay["hold_id"] != hold_id:
                    raise IdempotencyConflictError(
                        "Payment idempotency_key reused for a different trip or hold"
                    )
                cached_amount = int(existing_pay["amount_paise"])
                cached_status = str(existing_pay["status"])
                cached_payload: dict[str, Any] = {
                    "success": cached_status == "SUCCEEDED",
                    "idempotent_replay": True,
                    "payment_id": existing_pay["payment_id"],
                    "trip_id": existing_pay["trip_id"],
                    "hold_id": existing_pay["hold_id"],
                    "amount_paise": cached_amount,
                    "amount_rupees": format_rupees_decimal(cached_amount),
                    "payment_method": existing_pay["payment_method"],
                    "status": cached_status,
                    "idempotency_key": existing_pay["idempotency_key"],
                    "created_at": existing_pay["created_at"],
                }
                if cached_status == "DECLINED":
                    cached_payload["error"] = "DECLINED_INSUFFICIENT_FUNDS"
                    cached_payload["message"] = (
                        "Payment was declined due to insufficient funds. "
                        "Try another payment method or select a lower-cost option."
                    )
                elif cached_status == "FAILED":
                    cached_payload["error"] = "PAYMENT_TIMEOUT"
                    cached_payload["message"] = (
                        "Simulated payment gateway timeout. Retry with a fresh attempt."
                    )
                else:
                    cached_payload["message"] = "Payment authorized. Call commit_hold to finalize booking."
                return cached_payload

        err, amount_paise, _ = await _validate_hold_for_payment(db, trip_id, hold_id)
        if err is not None or amount_paise is None:
            return err  # type: ignore[return-value]

        if method_norm not in VALID_PAYMENT_METHODS:
            return {
                "success": False,
                "error": "INVALID_PAYMENT_METHOD",
                "message": f"payment_method must be one of {', '.join(VALID_PAYMENT_METHODS)}.",
            }

        if scenario_norm not in VALID_PAYMENT_SCENARIOS:
            return {
                "success": False,
                "error": "INVALID_SCENARIO",
                "message": f"scenario must be one of {', '.join(VALID_PAYMENT_SCENARIOS)}.",
            }

        payment_id = f"PAY-{uuid.uuid4().hex[:12].upper()}"
        if scenario_norm == "SUCCESS":
            status_val = "SUCCEEDED"
        elif scenario_norm == "DECLINED_INSUFFICIENT_FUNDS":
            status_val = "DECLINED"
        else:
            status_val = "FAILED"

        await db.execute(
            "INSERT INTO payments "
            "(payment_id, trip_id, hold_id, amount_paise, payment_method, status, idempotency_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payment_id,
                trip_id,
                hold_id,
                amount_paise,
                method_norm,
                status_val,
                clean_key,
                now_iso,
            ),
        )

    if status_val == "SUCCEEDED":
        return {
            "success": True,
            "payment_id": payment_id,
            "trip_id": trip_id,
            "hold_id": hold_id,
            "amount_paise": amount_paise,
            "amount_rupees": format_rupees_decimal(amount_paise),
            "payment_method": method_norm,
            "status": "SUCCEEDED",
            "idempotency_key": clean_key,
            "created_at": now_iso,
            "message": "Payment authorized. Call commit_hold to finalize booking and issue PNR.",
        }
    if status_val == "DECLINED":
        return {
            "success": False,
            "error": "DECLINED_INSUFFICIENT_FUNDS",
            "payment_id": payment_id,
            "trip_id": trip_id,
            "hold_id": hold_id,
            "amount_paise": amount_paise,
            "amount_rupees": format_rupees_decimal(amount_paise),
            "payment_method": method_norm,
            "status": "DECLINED",
            "idempotency_key": clean_key,
            "created_at": now_iso,
            "message": (
                "Payment was declined due to insufficient funds. Hold remains intact; "
                "ask the customer to try another payment method or pick a lower-cost option."
            ),
        }
    return {
        "success": False,
        "error": "PAYMENT_TIMEOUT",
        "payment_id": payment_id,
        "trip_id": trip_id,
        "hold_id": hold_id,
        "amount_paise": amount_paise,
        "amount_rupees": format_rupees_decimal(amount_paise),
        "payment_method": method_norm,
        "status": "FAILED",
        "idempotency_key": clean_key,
        "created_at": now_iso,
        "message": (
            "Simulated payment gateway timeout. Hold remains intact; "
            "retry payment with a new attempt or another payment method."
        ),
    }


async def initiate_payment(
    db: aiosqlite.Connection,
    trip_id: str,
    hold_id: str,
    idempotency_key: str | None = None,
    verification_code: str | None = None,
) -> dict[str, Any]:
    """Create an out-of-band AWAITING_PAYMENT intent for an active hold inside BEGIN IMMEDIATE."""
    if not isinstance(trip_id, str) or not trip_id.strip():
        return {"success": False, "error": "TRIP_NOT_FOUND", "message": "trip_id must be non-empty."}

    if idempotency_key is not None and (
        not isinstance(idempotency_key, str) or not idempotency_key.strip()
    ):
        raise LedgerError("idempotency_key must be a non-empty string when provided")

    clean_key = idempotency_key.strip() if idempotency_key is not None else None
    now_iso = _utc_now().isoformat()

    async with begin_immediate(db):
        async with db.execute(
            "SELECT trip_id FROM trips WHERE trip_id = ?",
            (trip_id,),
        ) as cur:
            trip_row = await cur.fetchone()
        if trip_row is None:
            return {"success": False, "error": "TRIP_NOT_FOUND", "message": f"Trip not found: {trip_id}"}

        await verify_trip_code(db, trip_id, verification_code)

        if clean_key is not None:
            async with db.execute(
                "SELECT payment_id, trip_id, hold_id, amount_paise, payment_method, status, idempotency_key, created_at "
                "FROM payments WHERE idempotency_key = ?",
                (clean_key,),
            ) as cur:
                existing_pay = await cur.fetchone()
            if existing_pay is not None:
                if existing_pay["trip_id"] != trip_id or existing_pay["hold_id"] != hold_id:
                    raise IdempotencyConflictError(
                        "Payment idempotency_key reused for a different trip or hold"
                    )
                cached_amount = int(existing_pay["amount_paise"])
                return {
                    "success": True,
                    "idempotent_replay": True,
                    "payment_intent_id": existing_pay["payment_id"],
                    "payment_id": existing_pay["payment_id"],
                    "trip_id": existing_pay["trip_id"],
                    "hold_id": existing_pay["hold_id"],
                    "amount_paise": cached_amount,
                    "amount_rupees": format_rupees_decimal(cached_amount),
                    "payment_method": existing_pay["payment_method"],
                    "status": str(existing_pay["status"]),
                    "idempotency_key": existing_pay["idempotency_key"],
                    "created_at": existing_pay["created_at"],
                }

        err, amount_paise, _ = await _validate_hold_for_payment(db, trip_id, hold_id)
        if err is not None or amount_paise is None:
            return err  # type: ignore[return-value]

        payment_intent_id = f"PAY-{uuid.uuid4().hex[:12].upper()}"
        await db.execute(
            "INSERT INTO payments "
            "(payment_id, trip_id, hold_id, amount_paise, payment_method, status, idempotency_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payment_intent_id,
                trip_id,
                hold_id,
                amount_paise,
                "PENDING",
                "AWAITING_PAYMENT",
                clean_key,
                now_iso,
            ),
        )

    return {
        "success": True,
        "payment_intent_id": payment_intent_id,
        "payment_id": payment_intent_id,
        "trip_id": trip_id,
        "hold_id": hold_id,
        "amount_paise": amount_paise,
        "amount_rupees": format_rupees_decimal(amount_paise),
        "payment_method": "PENDING",
        "status": "AWAITING_PAYMENT",
        "idempotency_key": clean_key,
        "created_at": now_iso,
    }


async def check_payment_status(
    db: aiosqlite.Connection,
    trip_id: str,
    payment_intent_id: str,
    verification_code: str | None = None,
) -> dict[str, Any]:
    """Check current payment intent status scoped strictly to (trip_id, payment_intent_id)."""
    if not isinstance(trip_id, str) or not trip_id.strip():
        return {"success": False, "error": "TRIP_NOT_FOUND", "message": "trip_id must be non-empty."}
    if not isinstance(payment_intent_id, str) or not payment_intent_id.strip():
        return {
            "success": False,
            "error": "PAYMENT_NOT_FOUND",
            "message": "payment_intent_id must be non-empty.",
        }

    async with db.execute(
        "SELECT trip_id FROM trips WHERE trip_id = ?",
        (trip_id,),
    ) as cur:
        trip_row = await cur.fetchone()
    if trip_row is None:
        return {"success": False, "error": "TRIP_NOT_FOUND", "message": f"Trip not found: {trip_id}"}

    await verify_trip_code(db, trip_id, verification_code)

    async with db.execute(
        "SELECT payment_id, trip_id, hold_id, amount_paise, payment_method, status, created_at "
        "FROM payments WHERE payment_id = ? AND trip_id = ?",
        (payment_intent_id.strip(), trip_id),
    ) as cur:
        row = await cur.fetchone()

    if row is None:
        return {
            "success": False,
            "error": "PAYMENT_NOT_FOUND",
            "message": "Payment intent not found for this trip.",
        }

    amount_paise = int(row["amount_paise"])
    return {
        "success": True,
        "payment_intent_id": row["payment_id"],
        "payment_id": row["payment_id"],
        "trip_id": row["trip_id"],
        "hold_id": row["hold_id"],
        "amount_paise": amount_paise,
        "amount_rupees": format_rupees_decimal(amount_paise),
        "payment_method": row["payment_method"],
        "status": row["status"],
        "created_at": row["created_at"],
    }


async def get_oob_payment_page_data(
    db: aiosqlite.Connection,
    payment_intent_id: str,
) -> dict[str, Any] | None:
    """Fetch public checkout display metadata for GET /pay/{payment_intent_id}."""
    if not isinstance(payment_intent_id, str) or not payment_intent_id.strip():
        return None
    async with db.execute(
        "SELECT p.payment_id, p.trip_id, p.hold_id, p.amount_paise, p.payment_method, p.status, "
        "COALESCE(i.title, 'Trip Booking Hold') AS item_title, t.destination AS destination "
        "FROM payments p "
        "JOIN trips t ON t.trip_id = p.trip_id "
        "LEFT JOIN itinerary_items i ON i.item_id = p.hold_id AND i.trip_id = p.trip_id "
        "WHERE p.payment_id = ?",
        (payment_intent_id.strip(),),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    amount_paise = int(row["amount_paise"])
    return {
        "payment_intent_id": row["payment_id"],
        "hold_id": row["hold_id"],
        "amount_paise": amount_paise,
        "amount_rupees": format_rupees_decimal(amount_paise),
        "payment_method": row["payment_method"],
        "status": row["status"],
        "item_title": row["item_title"],
        "destination": row["destination"],
    }


async def submit_oob_payment(
    db: aiosqlite.Connection,
    payment_intent_id: str,
    pin: str,
    payment_method: str = "UPI",
) -> dict[str, Any]:
    """Process out-of-band checkout PIN submission inside BEGIN IMMEDIATE without storing or logging the PIN."""
    if not isinstance(payment_intent_id, str) or not payment_intent_id.strip():
        return {"found": False}

    method_norm = str(payment_method or "UPI").strip().upper()
    if method_norm not in VALID_PAYMENT_METHODS:
        method_norm = "UPI"
    pin_ok = str(pin or "").strip() == "1234"

    async with begin_immediate(db):
        async with db.execute(
            "SELECT payment_id, trip_id, hold_id, amount_paise, payment_method, status "
            "FROM payments WHERE payment_id = ?",
            (payment_intent_id.strip(),),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return {"found": False}

        amount_paise = int(row["amount_paise"])
        if row["status"] == "SUCCEEDED":
            return {
                "found": True,
                "payment_intent_id": row["payment_id"],
                "hold_id": row["hold_id"],
                "amount_paise": amount_paise,
                "amount_rupees": format_rupees_decimal(amount_paise),
                "payment_method": row["payment_method"],
                "status": "SUCCEEDED",
            }

        async with db.execute(
            "SELECT status, hold_expires_at FROM itinerary_items WHERE item_id = ? AND trip_id = ?",
            (row["hold_id"], row["trip_id"]),
        ) as cur:
            hold_row = await cur.fetchone()
        hold_expired = (
            hold_row is None
            or hold_row["status"] != "HELD"
            or hold_row["hold_expires_at"] is None
            or _utc_now() >= datetime.fromisoformat(hold_row["hold_expires_at"])
        )
        if hold_expired:
            await db.execute(
                "UPDATE payments SET status = 'DECLINED', payment_method = ? WHERE payment_id = ? AND trip_id = ?",
                (method_norm, row["payment_id"], row["trip_id"]),
            )
            return {
                "found": True,
                "payment_intent_id": row["payment_id"],
                "hold_id": row["hold_id"],
                "amount_paise": amount_paise,
                "amount_rupees": format_rupees_decimal(amount_paise),
                "payment_method": method_norm,
                "status": "DECLINED",
                "reason": "Hold is no longer active or has expired.",
            }

        new_status = "SUCCEEDED" if pin_ok else "DECLINED"
        await db.execute(
            "UPDATE payments SET status = ?, payment_method = ? WHERE payment_id = ? AND trip_id = ?",
            (new_status, method_norm, row["payment_id"], row["trip_id"]),
        )

    return {
        "found": True,
        "payment_intent_id": row["payment_id"],
        "hold_id": row["hold_id"],
        "amount_paise": amount_paise,
        "amount_rupees": format_rupees_decimal(amount_paise),
        "payment_method": method_norm,
        "status": new_status,
    }
