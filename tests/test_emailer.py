"""Unit tests for Resend HTTPS (port 443) confirmation email dispatch."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from backend.emailer import _send_via_resend_https


@pytest.mark.asyncio
async def test_resend_email_success():
    """Verify Authorization header, JSON payload with base64 .ics attachment, and DELIVERED status."""
    ics_text = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    expected_b64 = base64.b64encode(ics_text.encode("utf-8")).decode("ascii")

    mock_resp = MagicMock()
    mock_resp.status = 201
    mock_resp.read.return_value = b'{"id": "re_msg_987"}'

    with patch.dict(
        os.environ,
        {
            "RESEND_API_KEY": "re_test_12345",
            "HIPB_SENDER_EMAIL": "onboarding@resend.dev",
        },
    ):
        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
            res = await _send_via_resend_https(
                to_email="alden@gmail.com",
                subject="Trip Receipt",
                html_body="<h1>Confirmed</h1>",
                ics_content=ics_text,
            )

            assert res == {
                "delivery_status": "DELIVERED",
                "message_id": "re_msg_987",
                "recipient": "alden@gmail.com",
            }
            mock_urlopen.assert_called_once()
            req = mock_urlopen.call_args.args[0]
            assert req.full_url == "https://api.resend.com/emails"
            assert req.get_method() == "POST"
            assert req.get_header("Authorization") == "Bearer re_test_12345"
            assert req.get_header("Content-type") == "application/json"
            assert req.get_header("User-agent") == "hear-it-pick-it-book-it/1.0"

            sent_payload = json.loads(req.data.decode("utf-8"))
            assert sent_payload["from"] == "Hear It, Pick It, Book It <onboarding@resend.dev>"
            assert sent_payload["to"] == ["alden@gmail.com"]
            assert sent_payload["subject"] == "Trip Receipt"
            assert sent_payload["html"] == "<h1>Confirmed</h1>"
            assert sent_payload["attachments"] == [
                {"filename": "trip_itinerary.ics", "content": expected_b64}
            ]

            # Omitting ics_content omits attachments field
            mock_urlopen.reset_mock()
            mock_resp.status = 200
            mock_resp.read.return_value = b'{"id": "re_msg_988"}'
            res_no_ics = await _send_via_resend_https(
                to_email="alden@gmail.com",
                subject="No ICS",
                html_body="<p>Hi</p>",
                ics_content=None,
            )
            assert res_no_ics["delivery_status"] == "DELIVERED"
            req2 = mock_urlopen.call_args.args[0]
            assert "attachments" not in json.loads(req2.data.decode("utf-8"))


@pytest.mark.asyncio
async def test_resend_email_missing_api_key(caplog):
    """Verify clean fallback to MOCKED_SENT without crashing when RESEND_API_KEY is empty."""
    with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
        with patch.dict(os.environ, {"RESEND_API_KEY": ""}):
            res = await _send_via_resend_https(
                to_email="alden@gmail.com",
                subject="Trip Receipt",
                html_body="<p>Receipt</p>",
            )

    assert res["delivery_status"] == "MOCKED_SENT"
    assert res["message_id"].startswith("HIPB-MOCK-")
    assert res["recipient"] == "alden@gmail.com"
    assert "[EMAIL] RESEND_API_KEY not configured. Falling back to MOCKED_SENT." in caplog.text


@pytest.mark.asyncio
async def test_resend_email_http_error(caplog):
    """Verify graceful FAILED handling when Resend returns 4xx/5xx HTTPError or URLError."""
    http_err = urllib.error.HTTPError(
        url="https://api.resend.com/emails",
        code=422,
        msg="Unprocessable Entity",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(b'{"message": "Invalid sender domain"}'),
    )

    with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_12345"}):
            with patch("urllib.request.urlopen", side_effect=http_err):
                res = await _send_via_resend_https(
                    to_email="alden@gmail.com",
                    subject="Trip Receipt",
                    html_body="<p>Receipt</p>",
                )

    assert res["delivery_status"] == "FAILED"
    assert res["recipient"] == "alden@gmail.com"
    assert "422" in res["error"]
    assert "Invalid sender domain" in res["error"]
    assert "[EMAIL] Resend API error:" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hipb.emailer"):
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_12345"}):
            with patch(
                "urllib.request.urlopen",
                side_effect=urllib.error.URLError("DNS lookup failed"),
            ):
                res_url = await _send_via_resend_https(
                    to_email="alden@gmail.com",
                    subject="Trip Receipt",
                    html_body="<p>Receipt</p>",
                )

    assert res_url["delivery_status"] == "FAILED"
    assert "DNS lookup failed" in res_url["error"]
    assert "[EMAIL] Resend API error:" in caplog.text
