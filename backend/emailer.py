"""Verified Gmail SMTP confirmation receipts backed by SQLite."""

from __future__ import annotations

import hashlib
import html
import os
import smtplib
import uuid
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

import aiosqlite

from backend.db import begin_immediate
from backend.group import compute_group_split
from backend.itinerary import get_itinerary_and_ledger
from backend.ledger import IdempotencyConflictError, LedgerError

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


def _format_rupees(paise: int) -> str:
    sign = "-" if paise < 0 else ""
    abs_p = abs(paise)
    if abs_p % 100 == 0:
        return f"{sign}₹{abs_p // 100:,}"
    return f"{sign}₹{abs_p / 100:,.2f}"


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

    text_lines = [
        f"Trip ID: {trip_id}",
        f"Destination: {destination}",
        "",
        "Itinerary Items:",
    ]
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
        text_lines.append(f"- {t['name']} ({t['email']}): {owed_str}")
        split_html_items.append(
            f"<li>{html.escape(t['name'])} ({html.escape(t['email'])}): {html.escape(owed_str)}</li>"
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


async def send_confirmation_email(
    db: aiosqlite.Connection,
    trip_id: str,
    recipient_email: str,
    idempotency_key: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build and send (or dry-run) a verified itinerary + Hamilton split receipt."""
    recipient_email = _validate_recipient_email(recipient_email)
    state = await get_itinerary_and_ledger(db, trip_id)
    group_split = (await compute_group_split(db, trip_id)).model_dump()

    subject, text_body, html_body = _build_receipt_bodies(
        trip_id=trip_id,
        destination=state["destination"],
        items=state["items"],
        ledger=state["ledger"],
        group_split=group_split,
    )

    receipt_id = idempotency_key

    async with db.execute(
        "SELECT receipt_id, trip_id, recipient_email, provider_message_id, sent_at "
        "FROM email_receipts WHERE receipt_id = ?",
        (receipt_id,),
    ) as cur:
        existing = await cur.fetchone()

    if existing is not None:
        if existing["trip_id"] != trip_id or existing["recipient_email"] != recipient_email:
            raise IdempotencyConflictError(
                "Idempotency key reused for a different trip or recipient email"
            )
        existing_dict = dict(existing)
        is_mock = str(existing_dict.get("provider_message_id") or "").startswith("<mock-")
        return {
            **existing_dict,
            "subject": subject,
            "text_body": text_body,
            "html_body": html_body,
            "dry_run": dry_run or is_mock,
            "delivery_status": "DRY_RUN" if (dry_run or is_mock) else "LIVE_SENT",
            "smtp_error": None,
        }

    gmail_addr = os.getenv("GMAIL_ADDRESS", "").strip()
    gmail_pass = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    use_dry_run = dry_run or not (gmail_addr and gmail_pass)

    if use_dry_run:
        digest = hashlib.sha256(
            f"{trip_id}:{recipient_email}:{idempotency_key}".encode("utf-8")
        ).hexdigest()[:12]
        provider_message_id = f"<mock-{digest}@hipb.local>"
        delivery_status = "DRY_RUN"
    else:
        msg_id = f"<{uuid.uuid4().hex}@hipb.local>"
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = gmail_addr
        msg["To"] = recipient_email
        msg["Message-ID"] = msg_id
        msg.attach(MIMEText(text_body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        try:
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(gmail_addr, gmail_pass)
                server.sendmail(gmail_addr, [recipient_email], msg.as_string())
        except (smtplib.SMTPException, OSError) as exc:
            return {
                "receipt_id": receipt_id,
                "trip_id": trip_id,
                "recipient_email": recipient_email,
                "provider_message_id": None,
                "sent_at": None,
                "subject": subject,
                "dry_run": False,
                "delivery_status": "FAILED",
                "smtp_error": str(exc),
            }
        provider_message_id = msg_id
        delivery_status = "LIVE_SENT"

    sent_at = datetime.now(timezone.utc).isoformat()
    async with begin_immediate(db):
        await db.execute(
            "INSERT INTO email_receipts "
            "(receipt_id, trip_id, recipient_email, provider_message_id, sent_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (receipt_id, trip_id, recipient_email, provider_message_id, sent_at),
        )

    async with db.execute(
        "SELECT receipt_id, trip_id, recipient_email, provider_message_id, sent_at "
        "FROM email_receipts WHERE receipt_id = ?",
        (receipt_id,),
    ) as cur:
        persisted = dict(await cur.fetchone())

    return {
        **persisted,
        "subject": subject,
        "text_body": text_body,
        "html_body": html_body,
        "dry_run": use_dry_run,
        "delivery_status": delivery_status,
        "smtp_error": None,
    }
