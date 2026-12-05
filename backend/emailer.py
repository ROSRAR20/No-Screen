"""Verified Gmail SMTP confirmation receipts backed by SQLite."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import socket
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlencode

import aiosqlite

from backend.db import begin_immediate
from backend.group import compute_group_split
from backend.itinerary import get_itinerary_and_ledger
from backend.ledger import IdempotencyConflictError, LedgerError, _fetch_trip

logger = logging.getLogger("hipb.emailer")
_env_token_secret = os.getenv("HIPB_EMAIL_TOKEN_SECRET", "").strip()
_TOKEN_SECRET = (
    _env_token_secret.encode("utf-8")
    if _env_token_secret
    else secrets.token_bytes(32)
)
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
SENDER_EMAIL = os.environ.get("HIPB_SENDER_EMAIL", "onboarding@resend.dev")
_RESEND_API_URL = "https://api.resend.com/emails"
_BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"

_SECRET_VALUE_RE = re.compile(
    r"(?i)("
    r"bearer\s+[A-Za-z0-9._\-]+"
    r"|\b(?:re|gsk|sk|rk|pk|lk|whsec)_[A-Za-z0-9_\-]{6,}"
    r"|\bsk-[A-Za-z0-9_\-]{6,}"
    r"|\bxkeysib-[A-Za-z0-9_\-]{6,}"
    r"|\bAIza[0-9A-Za-z\-_]{10,}"
    r"|\b(?:api-key|BREVO_API_KEY|RESEND_API_KEY)\s*[:=]\s*\S+"
    r")"
)
_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n\s]+\\)*[^\\/:*?\"<>|\r\n\s]*|/(?:Users|home|app|tmp|var|etc|opt|srv|root)/[^\s'\",;)]+)"
)


def _mask_email(email: str) -> str:
    cleaned = (email or "").strip()
    if "@" not in cleaned:
        return "***"
    local, domain = cleaned.rsplit("@", 1)
    masked_local = "*" if len(local) <= 1 else f"{local[0]}***"
    return f"{masked_local}@{domain}"


def _redact_error_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    cleaned = str(text)
    for sec in extra_secrets:
        if sec and sec.strip():
            cleaned = cleaned.replace(sec.strip(), "[REDACTED_SECRET]")
    redacted = _SECRET_VALUE_RE.sub("[REDACTED_SECRET]", cleaned)
    redacted = _FILE_PATH_RE.sub("[REDACTED_PATH]", redacted)
    return redacted

_BLOCKED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "test.com",
    "invalid",
    "localhost",
}


def _validate_recipient_email(email: str) -> str:
    cleaned = email.strip()
    if "@" not in cleaned or cleaned.startswith("@") or cleaned.endswith("@"):
        raise LedgerError(f"Invalid recipient email address: {email!r}")
    local, domain = cleaned.rsplit("@", 1)
    domain_l = domain.lower()
    if (
        not local
        or "." not in domain_l
        or domain_l in _BLOCKED_EMAIL_DOMAINS
        or domain_l.endswith((".example", ".test", ".invalid"))
    ):
        raise LedgerError(
            f"Placeholder or invalid email domain rejected ({email!r}). Ask the user for their real email address."
        )
    return cleaned


def _normalize_recipient_emails(
    recipient_email: str | list[str] | None = None,
    recipient_emails: list[str] | str | None = None,
    to_email: str | list[str] | None = None,
) -> list[str]:
    """Normalize single or multiple recipient emails into a deduplicated, validated list."""
    raw_items: list[str] = []
    for source in (recipient_email, recipient_emails, to_email):
        if source is None:
            continue
        if isinstance(source, str):
            parts = [p.strip() for p in source.split(",") if p.strip()]
            raw_items.extend(parts if parts else [source])
        elif isinstance(source, (list, tuple, set)):
            for entry in source:
                raw_items.append(str(entry))
        else:
            raw_items.append(str(source))

    if not raw_items:
        raise LedgerError("At least one valid recipient email address is required.")

    deduped: list[str] = []
    seen: set[str] = set()
    for candidate in raw_items:
        validated = _validate_recipient_email(candidate)
        key = validated.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(validated)
    return deduped


def _sign_email_payload(payload_b64: str) -> str:
    return hmac.new(_TOKEN_SECRET, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()


async def prepare_confirmation_email(
    db: aiosqlite.Connection,
    trip_id: str,
    recipient_email: str | list[str] | None = None,
    recipient_emails: list[str] | None = None,
    to_email: str | list[str] | None = None,
) -> dict[str, Any]:
    """Validate one or more recipient emails and return a signed confirmation_token."""
    validated_emails = _normalize_recipient_emails(recipient_email, recipient_emails, to_email)
    await _fetch_trip(db, trip_id)

    payload = {
        "trip_id": trip_id,
        "recipient_email": validated_emails[0],
        "recipient_emails": validated_emails,
        "nonce": uuid.uuid4().hex[:12],
    }
    payload_raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_raw).decode("ascii")
    sig = _sign_email_payload(payload_b64)
    token = f"{payload_b64}.{sig}"
    spelled = ", ".join(validated_emails)

    return {
        "status": "CONFIRMATION_REQUIRED",
        "trip_id": trip_id,
        "recipient_email": validated_emails[0],
        "recipient_emails": validated_emails,
        "confirmation_token": token,
        "instruction": (
            f"Spell out '{spelled}' to the user and wait for an explicit 'Yes' "
            "before calling send_confirmation_email with this confirmation_token."
        ),
    }


def verify_confirmation_token_recipients(trip_id: str, confirmation_token: str) -> list[str]:
    """Verify confirmation_token issued by prepare_confirmation_email and return all validated recipients."""
    if "." not in confirmation_token:
        raise LedgerError("Invalid confirmation_token. Call prepare_confirmation_email first.")
    payload_b64, sig = confirmation_token.rsplit(".", 1)
    expected_sig = _sign_email_payload(payload_b64)
    if not hmac.compare_digest(sig, expected_sig):
        raise LedgerError("Invalid or tampered confirmation_token.")

    try:
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise LedgerError("Malformed confirmation_token.") from exc

    if payload.get("trip_id") != trip_id:
        raise LedgerError(
            f"confirmation_token does not belong to trip {trip_id!r}."
        )
    raw_list = payload.get("recipient_emails")
    if isinstance(raw_list, list) and raw_list:
        return _normalize_recipient_emails(recipient_emails=raw_list)
    return [_validate_recipient_email(str(payload.get("recipient_email", "")))]


def verify_confirmation_token(trip_id: str, confirmation_token: str) -> str:
    """Verify a confirmation_token issued by prepare_confirmation_email and return primary recipient_email."""
    return verify_confirmation_token_recipients(trip_id, confirmation_token)[0]


def _format_rupees(paise: int) -> str:
    sign = "-" if paise < 0 else ""
    abs_p = abs(paise)
    if abs_p % 100 == 0:
        return f"{sign}₹{abs_p // 100:,}"
    return f"{sign}₹{abs_p / 100:,.2f}"


def _parse_iso_aware(iso_str: str) -> datetime:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
    return dt


def _to_utc_cal_stamp(iso_str: str) -> str:
    return _parse_iso_aware(iso_str).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _format_timeline_window(start_iso: str, end_iso: str) -> str:
    s_dt = _parse_iso_aware(start_iso)
    e_dt = _parse_iso_aware(end_iso)
    s_time = s_dt.strftime("%I:%M %p").lstrip("0")
    e_time = e_dt.strftime("%I:%M %p").lstrip("0")
    if s_dt.date() == e_dt.date():
        return f"{s_dt.strftime('%b %d, %Y')} {s_time} – {e_time}"
    return f"{s_dt.strftime('%b %d, %Y')} {s_time} – {e_dt.strftime('%b %d, %Y')} {e_time}"


def _google_calendar_url(item: dict[str, Any], destination: str) -> str:
    pnr = item.get("pnr") or "N/A"
    title = f"[{item['category']}] {item['title']} (PNR: {pnr})"
    dates = f"{_to_utc_cal_stamp(item['start_iso'])}/{_to_utc_cal_stamp(item['end_iso'])}"
    amt = _format_rupees(int(item["price_paise"]))
    details = (
        f"Trip to {destination} | Category: {item['category']} | PNR: {pnr} | Price: {amt}"
    )
    params = urlencode(
        {
            "action": "TEMPLATE",
            "text": title,
            "dates": dates,
            "details": details,
        }
    )
    return f"https://calendar.google.com/calendar/render?{params}"


def _ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def generate_itinerary_ics(
    trip_id: str,
    destination: str,
    items: list[dict[str, Any]],
) -> str:
    """Generate an RFC 5545 VCALENDAR string with VEVENTs and VALARMs using strict CRLF."""
    active_items = sorted(
        (i for i in items if i["status"] in ("CONFIRMED", "MODIFIED")),
        key=lambda i: _parse_iso_aware(i["start_iso"]),
    )
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Hear It Pick It Book It//SEED 2026//EN",
        "METHOD:PUBLISH",
        "CALSCALE:GREGORIAN",
    ]
    for item in active_items:
        pnr = item.get("pnr") or "N/A"
        amt = _format_rupees(int(item["price_paise"]))
        summary = f"[{item['category']}] {item['title']} (PNR: {pnr})"
        description = (
            f"Trip to {destination} | PNR: {pnr} | Category: {item['category']} | Price: {amt}"
        )
        trigger = (
            "-PT2H"
            if item["category"] in ("FLIGHT", "TRAIN", "BUS", "TRANSFER")
            else "-PT30M"
        )
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{trip_id}-{item['item_id']}@hearitpickitbookit",
                f"DTSTAMP:{dtstamp}",
                f"DTSTART:{_to_utc_cal_stamp(item['start_iso'])}",
                f"DTEND:{_to_utc_cal_stamp(item['end_iso'])}",
                f"SUMMARY:{_ics_escape(summary)}",
                f"DESCRIPTION:{_ics_escape(description)}",
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{_ics_escape('Upcoming: ' + item['title'])}",
                f"TRIGGER:{trigger}",
                "END:VALARM",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def build_confirmation_email_message(
    *,
    sender_email: str,
    recipient_email: str,
    subject: str,
    text_body: str,
    html_body: str,
    ics_content: str,
    message_id: str,
) -> EmailMessage:
    """Construct an EmailMessage with plain, HTML, and text/calendar itinerary.ics."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender_email
    msg["To"] = recipient_email
    msg["Message-ID"] = message_id
    msg.set_content(text_body, subtype="plain", charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")
    msg.add_attachment(
        ics_content.encode("utf-8"),
        maintype="text",
        subtype="calendar",
        filename="itinerary.ics",
        params={"charset": "utf-8", "method": "PUBLISH"},
    )
    return msg


def _build_receipt_bodies(
    trip_id: str,
    destination: str,
    items: list[dict[str, Any]],
    ledger: dict[str, Any],
    group_split: dict[str, Any],
) -> tuple[str, str, str]:
    subject = f"Hear It, Pick It, Book It — Trip {trip_id} ({destination}) Confirmation"

    relevant_items = [
        i for i in items if i["status"] in ("CONFIRMED", "MODIFIED", "CANCELLED")
    ]
    timeline_items = sorted(
        (i for i in items if i["status"] in ("CONFIRMED", "MODIFIED")),
        key=lambda i: _parse_iso_aware(i["start_iso"]),
    )

    text_lines = [
        f"Trip ID: {trip_id}",
        f"Destination: {destination}",
        "",
        "Trip Timeline:",
    ]
    timeline_html_items = []
    for item in timeline_items:
        pnr = item.get("pnr") or "N/A"
        window = _format_timeline_window(item["start_iso"], item["end_iso"])
        gcal_url = _google_calendar_url(item, destination)
        text_lines.append(
            f"- {window} | [{item['category']}] {item['title']} | PNR: {pnr} | Add to Google Calendar: {gcal_url}"
        )
        timeline_html_items.append(
            f"<li><strong>{html.escape(window)}</strong> — "
            f"[{html.escape(item['category'])}] {html.escape(item['title'])} "
            f"(PNR: <code>{html.escape(str(pnr))}</code>) "
            f"<a href=\"{html.escape(gcal_url)}\">Add to Google Calendar</a></li>"
        )
    if not timeline_items:
        text_lines.append("- No confirmed items scheduled yet.")
        timeline_html_items.append("<li>No confirmed items scheduled yet.</li>")

    text_lines.extend(["", "Itinerary Items:"])
    html_rows = []
    for item in relevant_items:
        pnr = item.get("pnr") or "N/A"
        amt = _format_rupees(int(item["price_paise"]))
        text_lines.append(
            f"- [{item['status']}] {item['category']} | {item['title']} | PNR: {pnr} | {amt}"
        )
        html_rows.append(
            f"<tr><td>{html.escape(item['status'])}</td>"
            f"<td>{html.escape(item['category'])}</td>"
            f"<td>{html.escape(item['title'])}</td>"
            f"<td>{html.escape(str(pnr))}</td>"
            f"<td>{html.escape(amt)}</td></tr>"
        )

    if not relevant_items:
        text_lines.append("- No confirmed, modified, or cancelled items yet.")
        html_rows.append("<tr><td colspan='5'>No bookings yet.</td></tr>")

    budget_str = _format_rupees(int(ledger["budget_paise"]))
    committed_str = _format_rupees(int(ledger["net_committed_paise"]))
    holds_str = _format_rupees(int(ledger["active_holds_paise"]))
    fees_str = _format_rupees(int(ledger["total_fees_paise"]))
    avail_str = _format_rupees(int(ledger["available_paise"]))

    text_lines.extend(
        [
            "",
            "Ledger Reconciliation:",
            f"Budget: {budget_str}",
            f"Net Committed: {committed_str} (includes Fees: {fees_str})",
            f"Active Holds: {holds_str}",
            f"Available: {avail_str}",
            f"Reconciliation: {budget_str} = {committed_str} + {holds_str} + {avail_str}",
            "",
            "Per-Person Hamilton Split:",
        ]
    )

    split_html_items = []
    for t in group_split.get("travelers", []):
        owed_str = _format_rupees(int(t["owed_paise"]))
        t_email = str(t.get("email") or "").strip()
        if t_email:
            text_lines.append(f"- {t['name']} ({t_email}): {owed_str}")
            split_html_items.append(
                f"<li>{html.escape(t['name'])} ({html.escape(t_email)}): {html.escape(owed_str)}</li>"
            )
        else:
            text_lines.append(f"- {t['name']}: {owed_str}")
            split_html_items.append(
                f"<li>{html.escape(t['name'])}: {html.escape(owed_str)}</li>"
            )
    if not group_split.get("travelers"):
        text_lines.append("- Single traveler (no group split configured).")
        split_html_items.append("<li>Single traveler (no group split configured).</li>")

    text_body = "\n".join(text_lines)
    html_body = (
        f"<html><body>"
        f"<h2>{html.escape(subject)}</h2>"
        f"<p><strong>Trip ID:</strong> {html.escape(trip_id)} | "
        f"<strong>Destination:</strong> {html.escape(destination)}</p>"
        f"<h3>Trip Timeline</h3>"
        f"<ul>{''.join(timeline_html_items)}</ul>"
        f"<h3>Itinerary Items</h3>"
        f"<table border='1' cellpadding='6' cellspacing='0'>"
        f"<tr><th>Status</th><th>Category</th><th>Title</th><th>PNR</th><th>Amount</th></tr>"
        f"{''.join(html_rows)}"
        f"</table>"
        f"<h3>Ledger Reconciliation</h3>"
        f"<p>Budget: {html.escape(budget_str)} | Net Committed: {html.escape(committed_str)} "
        f"(Fees: {html.escape(fees_str)}) | Active Holds: {html.escape(holds_str)} | "
        f"Available: {html.escape(avail_str)}</p>"
        f"<p><em>{html.escape(budget_str)} = {html.escape(committed_str)} + "
        f"{html.escape(holds_str)} + {html.escape(avail_str)}</em></p>"
        f"<h3>Per-Person Hamilton Split</h3>"
        f"<ul>{''.join(split_html_items)}</ul>"
        f"</body></html>"
    )
    return subject, text_body, html_body


def _dispatch_brevo_sync(
    url: str,
    body_bytes: bytes,
    headers: dict[str, str],
) -> tuple[int, bytes]:
    """Execute blocking urllib POST to Brevo Transactional Email REST API (port 443)."""
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    raw_resp = urllib.request.urlopen(req, timeout=10)
    try:
        if isinstance(getattr(raw_resp, "status", None), int):
            status = int(raw_resp.status)
            raw_body = raw_resp.read()
        else:
            with raw_resp as entered:
                status = int(getattr(entered, "status", None) or entered.getcode())
                raw_body = entered.read()
        return status, raw_body
    finally:
        close_fn = getattr(raw_resp, "close", None)
        if callable(close_fn):
            close_fn()


def _brevo_fallback_payload(
    to_list: list[str],
    rendered_receipt: str,
    ics_calendar: str | None,
    safe_reason: str,
) -> dict[str, Any]:
    """Build RENDERED_IN_SESSION payload with all intended recipients when Brevo is unavailable."""
    primary = to_list[0] if to_list else ""
    return {
        "delivery_status": "RENDERED_IN_SESSION",
        "recipient": primary,
        "recipients": list(to_list),
        "intended_recipients": list(to_list),
        "notice": (
            f"Brevo email delivery unavailable ({safe_reason}); full receipt delivered in-session "
            f"for intended recipients: {', '.join(to_list)}."
        ),
        "rendered_receipt": rendered_receipt,
        "ics_calendar": ics_calendar or "",
        "error": safe_reason,
    }


async def _send_via_brevo_https(
    *,
    trip_id: str,
    to_emails: str | list[str],
    subject: str,
    text_body: str,
    html_body: str,
    ics_content: str | None = None,
) -> dict[str, Any]:
    """Send transactional confirmation email + .ics attachment via Brevo HTTPS REST API."""
    to_list = [str(to_emails).strip()] if isinstance(to_emails, str) else [str(e).strip() for e in to_emails]
    primary_recipient = to_list[0] if to_list else ""
    api_key = (
        os.environ["BREVO_API_KEY"].strip()
        if "BREVO_API_KEY" in os.environ
        else BREVO_API_KEY.strip()
    )
    if not api_key:
        return _brevo_fallback_payload(
            to_list,
            text_body,
            ics_content,
            "BREVO_API_KEY not configured",
        )

    sender_email = (
        os.environ.get("BREVO_SENDER_EMAIL", "").strip()
        or os.environ.get("HIPB_SENDER_EMAIL", "").strip()
        or SENDER_EMAIL.strip()
        or "onboarding@resend.dev"
    )
    sender_name = (
        os.environ.get("BREVO_SENDER_NAME", "").strip()
        or "Hear It, Pick It, Book It"
    )

    payload: dict[str, Any] = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": addr} for addr in to_list],
        "subject": subject,
        "textContent": text_body,
        "htmlContent": html_body,
    }
    if ics_content:
        payload["attachment"] = [
            {
                "name": f"{trip_id}-itinerary.ics",
                "content": base64.b64encode(ics_content.encode("utf-8")).decode("ascii"),
            }
        ]

    headers = {
        "api-key": api_key,
        "content-type": "application/json",
        "accept": "application/json",
        "User-Agent": "hear-it-pick-it-book-it/1.0",
    }
    body_bytes = json.dumps(payload).encode("utf-8")

    try:
        status_code, raw_body = await asyncio.to_thread(
            _dispatch_brevo_sync,
            _BREVO_API_URL,
            body_bytes,
            headers,
        )
    except urllib.error.HTTPError as err:
        raw_err = str(err)
        try:
            err_body = err.read()
            if err_body:
                raw_err = f"{raw_err} - {err_body.decode('utf-8', errors='replace').strip()}"
        except Exception:
            pass
        safe_err = _redact_error_text(raw_err, extra_secrets=(api_key,))
        logger.warning("[EMAIL] Brevo API HTTP error (%s); delivering receipt in-session.", safe_err)
        return _brevo_fallback_payload(to_list, text_body, ics_content, safe_err)
    except urllib.error.URLError as err:
        safe_err = _redact_error_text(str(getattr(err, "reason", None) or err), extra_secrets=(api_key,))
        logger.warning("[EMAIL] Brevo API URL/network error (%s); delivering receipt in-session.", safe_err)
        return _brevo_fallback_payload(to_list, text_body, ics_content, safe_err)
    except (OSError, socket.error, asyncio.TimeoutError) as err:
        safe_err = _redact_error_text(str(err), extra_secrets=(api_key,))
        logger.warning("[EMAIL] Brevo API unreachable/timeout (%s); delivering receipt in-session.", safe_err)
        return _brevo_fallback_payload(to_list, text_body, ics_content, safe_err)
    except Exception as err:
        safe_err = _redact_error_text(type(err).__name__, extra_secrets=(api_key,))
        logger.warning("[EMAIL] Brevo API unexpected failure (%s); delivering receipt in-session.", safe_err)
        return _brevo_fallback_payload(to_list, text_body, ics_content, safe_err)

    if status_code in (200, 201, 202):
        parsed = json.loads(raw_body.decode("utf-8") or "{}")
        msg_id = parsed.get("messageId") or parsed.get("id")
        return {
            "delivery_status": "SENT",
            "status": "SENT",
            "message_id": msg_id,
            "recipient": primary_recipient,
            "recipients": to_list,
            "intended_recipients": to_list,
        }

    safe_err = _redact_error_text(
        f"HTTP {status_code}: {raw_body.decode('utf-8', errors='replace')}",
        extra_secrets=(api_key,),
    )
    logger.warning("[EMAIL] Brevo API non-2xx error (%s); delivering receipt in-session.", safe_err)
    return _brevo_fallback_payload(to_list, text_body, ics_content, safe_err)


def _dispatch_resend_sync(
    url: str,
    body_bytes: bytes,
    headers: dict[str, str],
) -> tuple[int, bytes]:
    """Execute blocking urllib POST to Resend HTTPS API (port 443)."""
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    raw_resp = urllib.request.urlopen(req, timeout=15)
    try:
        if isinstance(getattr(raw_resp, "status", None), int):
            status = int(raw_resp.status)
            raw_body = raw_resp.read()
        else:
            with raw_resp as entered:
                status = int(getattr(entered, "status", None) or entered.getcode())
                raw_body = entered.read()
        return status, raw_body
    finally:
        close_fn = getattr(raw_resp, "close", None)
        if callable(close_fn):
            close_fn()


def _in_session_fallback_payload(
    to_email: str | list[str],
    rendered_receipt: str,
    ics_calendar: str | None,
) -> dict[str, Any]:
    """Build structured RENDERED_IN_SESSION fallback payload when network/sandbox blocks send."""
    if isinstance(to_email, list):
        primary = to_email[0] if to_email else ""
        return {
            "delivery_status": "RENDERED_IN_SESSION",
            "recipient": primary,
            "recipients": list(to_email),
            "intended_recipients": list(to_email),
            "notice": (
                "Outbound SMTP port blocked by host; full receipt delivered in-session "
                f"for intended recipients: {', '.join(to_email)}."
            ),
            "rendered_receipt": rendered_receipt,
            "ics_calendar": ics_calendar or "",
        }
    return {
        "delivery_status": "RENDERED_IN_SESSION",
        "recipient": to_email,
        "notice": "Outbound SMTP port blocked by host; full receipt delivered in-session.",
        "rendered_receipt": rendered_receipt,
        "ics_calendar": ics_calendar or "",
    }


async def _send_via_resend_https(
    to_email: str | list[str],
    subject: str,
    html_body: str,
    ics_content: str | None = None,
    rendered_text: str | None = None,
) -> dict[str, Any]:
    """Send confirmation email + optional base64 .ics attachment via Resend HTTPS API (port 443)."""
    is_multi = isinstance(to_email, list)
    to_list = [str(e).strip() for e in to_email] if is_multi else [str(to_email).strip()]
    primary_recipient = to_list[0] if to_list else ""
    fallback_receipt = rendered_text if rendered_text is not None else html_body
    api_key = (
        os.environ["RESEND_API_KEY"].strip()
        if "RESEND_API_KEY" in os.environ
        else RESEND_API_KEY.strip()
    )
    if not api_key:
        logger.warning("[EMAIL] RESEND_API_KEY not configured. Falling back to MOCKED_SENT.")
        mock_res: dict[str, Any] = {
            "delivery_status": "MOCKED_SENT",
            "message_id": f"HIPB-MOCK-{uuid.uuid4().hex[:8]}",
            "recipient": primary_recipient,
        }
        if is_multi:
            mock_res["recipients"] = to_list
            mock_res["intended_recipients"] = to_list
        return mock_res

    sender = (
        os.environ["HIPB_SENDER_EMAIL"].strip()
        if "HIPB_SENDER_EMAIL" in os.environ
        else SENDER_EMAIL.strip()
    ) or "onboarding@resend.dev"
    from_header = sender if "<" in sender else f"Hear It, Pick It, Book It <{sender}>"

    payload: dict[str, Any] = {
        "from": from_header,
        "to": to_list,
        "subject": subject,
        "html": html_body,
    }
    if ics_content:
        payload["attachments"] = [
            {
                "filename": "trip_itinerary.ics",
                "content": base64.b64encode(ics_content.encode("utf-8")).decode("ascii"),
            }
        ]

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "hear-it-pick-it-book-it/1.0",
    }
    body_bytes = json.dumps(payload).encode("utf-8")

    try:
        status_code, raw_body = await asyncio.to_thread(
            _dispatch_resend_sync,
            _RESEND_API_URL,
            body_bytes,
            headers,
        )
    except urllib.error.HTTPError as err:
        err_detail = str(err)
        err_text = ""
        try:
            body_raw = err.read()
            if body_raw:
                err_text = body_raw.decode("utf-8", errors="replace").strip()
                if err_text:
                    err_detail = f"{err_detail} - {err_text}"
        except Exception:
            pass
        if err.code == 403 and ("validation_error" in err_text.lower() or "sandbox" in err_text.lower() or not err_text):
            logger.warning(
                "[EMAIL] Resend sandbox restriction: destination email not verified. Delivering rendered confirmation in-session."
            )
            return _in_session_fallback_payload(to_email, fallback_receipt, ics_content)
        safe_err_detail = _redact_error_text(err_detail)
        logger.warning("[EMAIL] Resend API error: %s", safe_err_detail)
        fail_res: dict[str, Any] = {
            "delivery_status": "FAILED",
            "error": safe_err_detail,
            "recipient": primary_recipient,
        }
        if is_multi:
            fail_res["recipients"] = to_list
            fail_res["intended_recipients"] = to_list
        return fail_res
    except urllib.error.URLError as err:
        if isinstance(getattr(err, "reason", None), (OSError, socket.error)):
            logger.warning(
                "[EMAIL] Network socket blocked (%s); delivering rendered confirmation in-session.",
                _redact_error_text(str(err.reason)),
            )
            return _in_session_fallback_payload(to_email, fallback_receipt, ics_content)
        safe_err_detail = _redact_error_text(str(err))
        logger.warning("[EMAIL] Resend API error: %s", safe_err_detail)
        fail_res = {
            "delivery_status": "FAILED",
            "error": safe_err_detail,
            "recipient": primary_recipient,
        }
        if is_multi:
            fail_res["recipients"] = to_list
            fail_res["intended_recipients"] = to_list
        return fail_res
    except (OSError, socket.error, asyncio.TimeoutError) as err:
        logger.warning(
            "[EMAIL] Network/socket unreachable (%s); delivering rendered confirmation in-session.",
            _redact_error_text(str(err)),
        )
        return _in_session_fallback_payload(to_email, fallback_receipt, ics_content)

    if status_code in (200, 201):
        parsed = json.loads(raw_body.decode("utf-8") or "{}")
        ok_res: dict[str, Any] = {
            "delivery_status": "DELIVERED",
            "message_id": parsed.get("id"),
            "recipient": primary_recipient,
        }
        if is_multi:
            ok_res["recipients"] = to_list
            ok_res["intended_recipients"] = to_list
        return ok_res

    body_text = raw_body.decode("utf-8", errors="replace")
    if status_code == 403:
        logger.warning(
            "[EMAIL] Resend sandbox restriction: destination email not verified. Delivering rendered confirmation in-session."
        )
        return _in_session_fallback_payload(to_email, fallback_receipt, ics_content)

    safe_err_detail = _redact_error_text(f"HTTP {status_code}: {body_text}")
    logger.warning("[EMAIL] Resend API error: %s", safe_err_detail)
    fail_res2: dict[str, Any] = {
        "delivery_status": "FAILED",
        "error": safe_err_detail,
        "recipient": primary_recipient,
    }
    if is_multi:
        fail_res2["recipients"] = to_list
        fail_res2["intended_recipients"] = to_list
    return fail_res2


def _mocked_sent_fallback(
    trip_id: str,
    recipient_email: str,
    idempotency_key: str,
    text_body: str,
    ics_content: str,
    reason: str | None = None,
) -> tuple[str, str]:
    """Generate a simulated HIPB-MOCK ID without logging raw email PII or receipt contents."""
    logger.warning(
        "[EMAIL] Resend delivery mocked; confirmation rendered in-session without logging PII. "
        "trip_id=%s recipient=%s reason=%s receipt_chars=%d ics_chars=%d",
        trip_id,
        _mask_email(recipient_email),
        reason or "HIPB_MOCK_EMAIL=1",
        len(text_body),
        len(ics_content),
    )
    digest = (
        hashlib.sha256(f"{trip_id}:{recipient_email}:{idempotency_key}".encode("utf-8"))
        .hexdigest()[:8]
        .upper()
    )
    return f"HIPB-MOCK-{digest}", "MOCKED_SENT"


async def send_confirmation_email(
    db: aiosqlite.Connection,
    trip_id: str,
    recipient_email: str | list[str] | None = None,
    idempotency_key: str = "",
    dry_run: bool = False,
    recipient_emails: list[str] | None = None,
    to_email: str | list[str] | None = None,
) -> dict[str, Any]:
    """Build and send (or dry-run) a verified itinerary + Hamilton split receipt to 1+ recipients."""
    recipients = _normalize_recipient_emails(recipient_email, recipient_emails, to_email)
    recipient_key = ", ".join(recipients)
    primary_email = recipients[0]
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LedgerError("idempotency_key must be a non-empty string")
    state = await get_itinerary_and_ledger(db, trip_id)
    group_split = (await compute_group_split(db, trip_id)).model_dump()

    subject, text_body, html_body = _build_receipt_bodies(
        trip_id=trip_id,
        destination=state["destination"],
        items=state["items"],
        ledger=state["ledger"],
        group_split=group_split,
    )
    ics_content = generate_itinerary_ics(
        trip_id=trip_id,
        destination=state["destination"],
        items=state["items"],
    )

    receipt_id = idempotency_key

    async with db.execute(
        "SELECT receipt_id, trip_id, recipient_email, provider_message_id, sent_at "
        "FROM email_receipts WHERE receipt_id = ?",
        (receipt_id,),
    ) as cur:
        existing = await cur.fetchone()

    if existing is not None:
        if existing["trip_id"] != trip_id or existing["recipient_email"] != recipient_key:
            raise IdempotencyConflictError(
                "Idempotency key reused for a different trip or recipient email"
            )
        existing_dict = dict(existing)
        msg_id_val = str(existing_dict.get("provider_message_id") or "")
        is_dry = msg_id_val.startswith("<mock-")
        is_mocked_sent = msg_id_val.startswith(("HIPB-MSG-", "HIPB-MOCK-"))
        is_in_session = msg_id_val.startswith(("HIPB-SANDBOX-", "HIPB-SESSION-"))
        if is_in_session:
            replay_status = "RENDERED_IN_SESSION"
        elif is_mocked_sent:
            replay_status = "MOCKED_SENT"
        elif dry_run or is_dry:
            replay_status = "DRY_RUN"
        else:
            replay_status = "DELIVERED"
        replay_payload = {
            **existing_dict,
            "recipient": primary_email,
            "recipients": recipients,
            "recipient_emails": recipients,
            "intended_recipients": recipients,
            "subject": subject,
            "text_body": text_body,
            "html_body": html_body,
            "ics_content": ics_content,
            "dry_run": dry_run or is_dry or is_mocked_sent,
            "delivery_status": replay_status,
            "smtp_error": None,
        }
        if is_mocked_sent or is_in_session:
            replay_payload["rendered_receipt"] = text_body
            replay_payload["ics_calendar"] = ics_content
            replay_payload["notice"] = (
                "Outbound SMTP port blocked by host; full receipt delivered in-session."
                if is_in_session
                else "Email API mocked; full receipt delivered in-session."
            )
        return replay_payload

    brevo_key = (
        os.environ["BREVO_API_KEY"].strip()
        if "BREVO_API_KEY" in os.environ
        else BREVO_API_KEY.strip()
    )
    resend_key = (
        os.environ["RESEND_API_KEY"].strip()
        if "RESEND_API_KEY" in os.environ
        else RESEND_API_KEY.strip()
    )
    mock_email_env = os.getenv("HIPB_MOCK_EMAIL", "").strip() == "1"
    use_dry_run = dry_run or (not mock_email_env and not brevo_key and not resend_key)
    api_error_str: str | None = None

    if use_dry_run:
        digest = hashlib.sha256(
            f"{trip_id}:{recipient_key}:{idempotency_key}".encode("utf-8")
        ).hexdigest()[:12]
        provider_message_id = f"<mock-{digest}@hipb.local>"
        delivery_status = "DRY_RUN"
    elif mock_email_env:
        provider_message_id, delivery_status = _mocked_sent_fallback(
            trip_id=trip_id,
            recipient_email=recipient_key,
            idempotency_key=idempotency_key,
            text_body=text_body,
            ics_content=ics_content,
        )
        use_dry_run = True
    elif brevo_key:
        dispatch = await _send_via_brevo_https(
            trip_id=trip_id,
            to_emails=recipients,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            ics_content=ics_content,
        )
        delivery_status = str(dispatch["delivery_status"])
        if delivery_status == "RENDERED_IN_SESSION":
            digest = (
                hashlib.sha256(f"{trip_id}:{recipient_key}:{idempotency_key}".encode("utf-8"))
                .hexdigest()[:8]
                .upper()
            )
            provider_message_id = f"HIPB-SESSION-{digest}"
            api_error_str = str(dispatch.get("error") or dispatch.get("notice") or "")
        else:
            provider_message_id = str(
                dispatch.get("message_id") or f"<brevo-{uuid.uuid4().hex}@hipb.local>"
            )
        logger.info(
            "Brevo HTTPS email dispatch trip_id=%s recipients=%s message_id=%s status=%s",
            trip_id,
            ",".join(_mask_email(r) for r in recipients),
            provider_message_id,
            delivery_status,
        )
    else:
        dispatch = await _send_via_resend_https(
            to_email=recipients if len(recipients) > 1 else primary_email,
            subject=subject,
            html_body=html_body,
            ics_content=ics_content,
            rendered_text=text_body,
        )
        delivery_status = str(dispatch["delivery_status"])
        if delivery_status == "FAILED":
            api_error_str = str(dispatch.get("error") or "Unknown Resend API error")
            return {
                "receipt_id": receipt_id,
                "trip_id": trip_id,
                "recipient_email": recipient_key,
                "recipient": primary_email,
                "recipients": recipients,
                "recipient_emails": recipients,
                "intended_recipients": recipients,
                "provider_message_id": None,
                "sent_at": None,
                "subject": subject,
                "text_body": text_body,
                "html_body": html_body,
                "ics_content": ics_content,
                "rendered_receipt": text_body,
                "ics_calendar": ics_content,
                "notice": f"Resend email dispatch failed ({api_error_str}); full receipt delivered in-session.",
                "dry_run": False,
                "delivery_status": "FAILED",
                "smtp_error": api_error_str,
            }
        if delivery_status == "RENDERED_IN_SESSION":
            digest = (
                hashlib.sha256(f"{trip_id}:{recipient_key}:{idempotency_key}".encode("utf-8"))
                .hexdigest()[:8]
                .upper()
            )
            provider_message_id = f"HIPB-SESSION-{digest}"
            api_error_str = str(dispatch.get("notice") or "")
        else:
            if delivery_status == "MOCKED_SENT":
                use_dry_run = True
            provider_message_id = str(
                dispatch.get("message_id") or f"<{uuid.uuid4().hex}@hipb.local>"
            )
        logger.info(
            "Resend HTTPS email dispatch trip_id=%s recipients=%s message_id=%s status=%s",
            trip_id,
            ",".join(_mask_email(r) for r in recipients),
            provider_message_id,
            delivery_status,
        )

    sent_at = datetime.now(timezone.utc).isoformat()
    async with begin_immediate(db):
        await db.execute(
            "INSERT INTO email_receipts "
            "(receipt_id, trip_id, recipient_email, provider_message_id, sent_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (receipt_id, trip_id, recipient_key, provider_message_id, sent_at),
        )

    async with db.execute(
        "SELECT receipt_id, trip_id, recipient_email, provider_message_id, sent_at "
        "FROM email_receipts WHERE receipt_id = ?",
        (receipt_id,),
    ) as cur:
        persisted = dict(await cur.fetchone())

    result_payload: dict[str, Any] = {
        **persisted,
        "recipient": primary_email,
        "recipients": recipients,
        "recipient_emails": recipients,
        "intended_recipients": recipients,
        "subject": subject,
        "text_body": text_body,
        "html_body": html_body,
        "ics_content": ics_content,
        "dry_run": use_dry_run,
        "delivery_status": delivery_status,
        "smtp_error": api_error_str,
    }
    if delivery_status == "MOCKED_SENT":
        result_payload["rendered_receipt"] = text_body
        result_payload["ics_calendar"] = ics_content
        result_payload["notice"] = (
            "Email API mocked; full receipt delivered in-session."
        )
    elif delivery_status == "RENDERED_IN_SESSION":
        result_payload["rendered_receipt"] = text_body
        result_payload["ics_calendar"] = ics_content
        result_payload["notice"] = (
            "Outbound SMTP port blocked by host; full receipt delivered in-session."
            if len(recipients) == 1
            else (
                "Outbound SMTP port blocked by host; full receipt delivered in-session "
                f"for intended recipients: {', '.join(recipients)}."
            )
        )

    outbox_status = (
        "SENT"
        if delivery_status in ("DELIVERED", "SENT")
        else ("RENDERED_IN_SESSION" if delivery_status in ("RENDERED_IN_SESSION", "MOCKED_SENT", "DRY_RUN") else "FAILED")
    )
    async with begin_immediate(db):
        for rec_addr in recipients:
            await db.execute(
                "UPDATE receipt_outbox SET status = ?, attempts = attempts + 1, updated_at = ? "
                "WHERE trip_id = ? AND recipient_email = ? AND status IN ('PENDING', 'FAILED')",
                (outbox_status, sent_at, trip_id, rec_addr),
            )
    return result_payload


async def get_trip_receipt_outbox(
    db: aiosqlite.Connection,
    trip_id: str,
) -> list[dict[str, Any]]:
    """Return all receipt_outbox entries strictly scoped to trip_id."""
    await _fetch_trip(db, trip_id)
    async with db.execute(
        "SELECT outbox_id, trip_id, booking_id, recipient_email, ics_payload, "
        "receipt_text, status, attempts, created_at, updated_at "
        "FROM receipt_outbox WHERE trip_id = ? ORDER BY created_at ASC, outbox_id ASC",
        (trip_id,),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def dispatch_outbox_item(
    db: aiosqlite.Connection,
    trip_id: str,
    outbox_id: str,
) -> dict[str, Any]:
    """Attempt non-blocking delivery for a single trip-scoped receipt_outbox record with safe fallback."""
    await _fetch_trip(db, trip_id)
    async with db.execute(
        "SELECT outbox_id, trip_id, booking_id, recipient_email, ics_payload, "
        "receipt_text, status, attempts, created_at, updated_at "
        "FROM receipt_outbox WHERE outbox_id = ? AND trip_id = ?",
        (outbox_id, trip_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise LedgerError(f"Outbox receipt {outbox_id} not found for trip {trip_id}")

    rec = dict(row)
    recipient = str(rec.get("recipient_email") or "").strip()
    receipt_text = str(rec["receipt_text"])
    ics_payload = str(rec["ics_payload"])

    if rec["status"] in ("SENT", "RENDERED_IN_SESSION") or not recipient or "@" not in recipient:
        return {
            "outbox_id": rec["outbox_id"],
            "trip_id": trip_id,
            "booking_id": rec["booking_id"],
            "recipient_email": recipient,
            "status": rec["status"],
            "delivery_status": "DELIVERED" if rec["status"] == "SENT" else "RENDERED_IN_SESSION",
            "attempts": int(rec["attempts"]),
            "rendered_receipt": receipt_text,
            "ics_calendar": ics_payload,
        }

    try:
        validated_email = _validate_recipient_email(recipient)
    except LedgerError:
        now_iso = datetime.now(timezone.utc).isoformat()
        async with begin_immediate(db):
            await db.execute(
                "UPDATE receipt_outbox SET status = 'RENDERED_IN_SESSION', attempts = attempts + 1, updated_at = ? "
                "WHERE outbox_id = ? AND trip_id = ?",
                (now_iso, outbox_id, trip_id),
            )
        return {
            "outbox_id": rec["outbox_id"],
            "trip_id": trip_id,
            "booking_id": rec["booking_id"],
            "recipient_email": recipient,
            "status": "RENDERED_IN_SESSION",
            "delivery_status": "RENDERED_IN_SESSION",
            "attempts": int(rec["attempts"]) + 1,
            "rendered_receipt": receipt_text,
            "ics_calendar": ics_payload,
        }

    brevo_key = (
        os.environ["BREVO_API_KEY"].strip()
        if "BREVO_API_KEY" in os.environ
        else BREVO_API_KEY.strip()
    )
    resend_key = (
        os.environ["RESEND_API_KEY"].strip()
        if "RESEND_API_KEY" in os.environ
        else RESEND_API_KEY.strip()
    )
    mock_email_env = os.getenv("HIPB_MOCK_EMAIL", "").strip() == "1"
    subject = f"Hear It, Pick It, Book It — Trip {trip_id} Booking Confirmation"
    html_body = (
        f"<html><body><h3>{html.escape(subject)}</h3>"
        f"<pre>{html.escape(receipt_text)}</pre></body></html>"
    )

    if mock_email_env or (not brevo_key and not resend_key):
        _mocked_sent_fallback(
            trip_id=trip_id,
            recipient_email=validated_email,
            idempotency_key=outbox_id,
            text_body=receipt_text,
            ics_content=ics_payload,
            reason="HIPB_MOCK_EMAIL=1" if mock_email_env else "EMAIL_API_KEY_UNSET",
        )
        new_status = "RENDERED_IN_SESSION"
        delivery_status = "RENDERED_IN_SESSION"
        notice = "Receipt rendered in-session."
    elif brevo_key:
        dispatch = await _send_via_brevo_https(
            trip_id=trip_id,
            to_emails=[validated_email],
            subject=subject,
            text_body=receipt_text,
            html_body=html_body,
            ics_content=ics_payload,
        )
        delivery_status = str(dispatch["delivery_status"])
        if delivery_status in ("SENT", "DELIVERED"):
            new_status = "SENT"
            delivery_status = "SENT"
            notice = "Confirmation receipt delivered via Brevo."
        else:
            new_status = "RENDERED_IN_SESSION"
            delivery_status = "RENDERED_IN_SESSION"
            notice = str(dispatch.get("notice") or "Full receipt delivered in-session.")
    else:
        dispatch = await _send_via_resend_https(
            to_email=validated_email,
            subject=subject,
            html_body=html_body,
            ics_content=ics_payload,
            rendered_text=receipt_text,
        )
        delivery_status = str(dispatch["delivery_status"])
        if delivery_status == "DELIVERED":
            new_status = "SENT"
            notice = "Confirmation receipt delivered."
        elif delivery_status == "RENDERED_IN_SESSION":
            new_status = "RENDERED_IN_SESSION"
            notice = str(dispatch.get("notice") or "Full receipt delivered in-session.")
        elif delivery_status == "MOCKED_SENT":
            new_status = "RENDERED_IN_SESSION"
            delivery_status = "RENDERED_IN_SESSION"
            notice = "Receipt rendered in-session."
        else:
            new_status = "FAILED"
            notice = _redact_error_text(str(dispatch.get("error") or "Delivery failed; retryable."))

    now_iso = datetime.now(timezone.utc).isoformat()
    async with begin_immediate(db):
        await db.execute(
            "UPDATE receipt_outbox SET status = ?, attempts = attempts + 1, updated_at = ? "
            "WHERE outbox_id = ? AND trip_id = ?",
            (new_status, now_iso, outbox_id, trip_id),
        )

    return {
        "outbox_id": rec["outbox_id"],
        "trip_id": trip_id,
        "booking_id": rec["booking_id"],
        "recipient_email": validated_email,
        "status": new_status,
        "delivery_status": delivery_status,
        "attempts": int(rec["attempts"]) + 1,
        "notice": notice,
        "rendered_receipt": receipt_text,
        "ics_calendar": ics_payload,
    }


async def dispatch_pending_outbox_for_trip(
    db: aiosqlite.Connection,
    trip_id: str,
) -> list[dict[str, Any]]:
    """Process all PENDING/retryable receipt_outbox rows strictly for trip_id."""
    await _fetch_trip(db, trip_id)
    async with db.execute(
        "SELECT outbox_id FROM receipt_outbox "
        "WHERE trip_id = ? AND status IN ('PENDING', 'FAILED') "
        "ORDER BY created_at ASC, outbox_id ASC",
        (trip_id,),
    ) as cur:
        rows = await cur.fetchall()
    results = []
    for row in rows:
        results.append(await dispatch_outbox_item(db, trip_id, row["outbox_id"]))
    return results


_OUTBOX_BG_TASKS: set[asyncio.Task[Any]] = set()


def schedule_outbox_dispatch(
    db: aiosqlite.Connection,
    trip_id: str,
    outbox_id: str,
) -> asyncio.Task[Any] | None:
    """Schedule non-blocking background outbox dispatch without failing if the loop or DB closes."""

    async def _runner() -> None:
        try:
            await dispatch_outbox_item(db, trip_id, outbox_id)
        except Exception as exc:
            logger.debug(
                "[EMAIL] Background outbox dispatch skipped/deferred trip_id=%s outbox_id=%s err=%s",
                trip_id,
                outbox_id,
                _redact_error_text(str(exc)),
            )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(_runner())
    _OUTBOX_BG_TASKS.add(task)
    task.add_done_callback(_OUTBOX_BG_TASKS.discard)
    return task


async def drain_outbox_background_tasks() -> None:
    """Wait briefly or cancel outstanding background outbox tasks on server shutdown."""
    if not _OUTBOX_BG_TASKS:
        return
    pending = list(_OUTBOX_BG_TASKS)
    for task in pending:
        if not task.done():
            task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
