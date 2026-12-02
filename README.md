# Hear It, Pick It, Book It

**SEED Hackathon 2026 — Sub-Theme: No Screens**

A screenless, voice-first Indian travel-booking assistant built around an append-only integer-paise SQLite ledger, a deterministic Rule-of-Three decision engine, linked itinerary change previews, Hamilton Cap-and-Redistribute group splits, and a typed MCP backend.

---

## Live Public MCP Endpoint

- **Streamable HTTP MCP URL:** `https://hear-it-pick-it-book-it.onrender.com/mcp` (zero authentication)
- **Health Keep-Alive Route:** `https://hear-it-pick-it-book-it.onrender.com/health` (`GET` -> HTTP `200 OK`, zero SQLite touch)

---

## Architecture Summary

- **Python `MCPServer` (`backend/mcp_server.py`):** Exposes 16 typed tools (`create_trip`, `search_top_three_options`, `record_rejection_note`, `hold_option`, `commit_hold`, `preview_itinerary_change`, `apply_itinerary_change`, `cancel_itinerary_item`, `get_itinerary_and_ledger`, `add_travelers`, `set_item_participants`, `set_category_budgets`, `compute_group_split`, `prepare_confirmation_email`, `send_confirmation_email`, plus judge-only `reset_demo_data`) with explicit `ToolAnnotations` over Streamable HTTP at `/mcp`.
- **SQLite WAL Append-Only Integer-Paise Ledger (`backend/schema.sql`, `backend/ledger.py`):** Stores all monetary amounts strictly as 64-bit integers in paise (`₹1 = 100 paise`), enforces `BEFORE UPDATE` / `BEFORE DELETE` immutability triggers on `ledger_entries`, supports pre-booking budget corrections, `14:00`/`11:00` hotel check-in/check-out normalization, and idempotent two-step `hold_option` -> `commit_hold` locking with deterministic PNRs (`HIPB-XXX-0000`).
- **Rule-of-Three Decision Engine & Multi-Modal Catalog (`backend/catalog.py`, `backend/decision.py`, `backend/itinerary.py`):** Filters `FLIGHT`, `TRAIN`, `BUS`, `HOTEL`, `ACTIVITY`, and `TRANSFER` options against available budget, category caps, persistent `rejection_notes`, and activity overlaps—returning at most 3 distinct archetypes (`best_value`, `balanced`, `convenience`) plus SHA-256 `preview_hash` linked dependency checks.
- **Hamilton Cap-and-Redistribute Group Splits (`backend/group.py`):** Splits bookings and cancellation fees across participating travelers (`set_item_participants` supports opting out by ID or name) with optional water-filling cap overflow redistribution (`redistribute_cap_overflow=True`), asserting `sum(owed_paise) == net_committed_paise` to the exact paisa.
- **LiveKit + Deepgram + Groq/Gemini Voice Pipeline (`voice/agent.py`, `voice/prompts.py`, `voice/normalizer.py`):** Wires `silero.VAD`, `deepgram.STT` (`nova-3`, `en-IN`, Indian travel keyterms, `endpointing_ms=800`), dynamic `turn_handling` endpointing, `llm.FallbackAdapter` (Groq -> Gemini failover), and `deepgram.TTS` (`aura-2-thalia-en`) connected to `/mcp`.
- **Verified Gmail SMTP Receipts + RFC 5545 `.ics` Calendar Invites (`backend/emailer.py`):** Two-step email confirmation (`prepare_confirmation_email` -> `send_confirmation_email`) over port 587 (`STARTTLS`) with a chronological Trip Timeline, one-click Google Calendar links, Hamilton split summary, and an inline `text/calendar` `itinerary.ics` attachment with `VALARM` reminders.

---

## Quickstart

### 1. Setup Environment
```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### 2. Run Full Test Suite
```bash
python -m pytest -v
```

### 3. Run the MCP Server Locally
```bash
python -m backend.mcp_server
```
- Streamable HTTP MCP endpoint: `http://127.0.0.1:8765/mcp`
- Health check: `http://127.0.0.1:8765/health`

### 4. Run the Voice Agent Locally (in a second terminal)
```bash
python -m voice.agent dev
```

### 5. Inspect Tools with MCP Inspector
```bash
npx @modelcontextprotocol/inspector
```
Connect using **Streamable HTTP** to `http://127.0.0.1:8765/mcp` (local) or `https://hear-it-pick-it-book-it.onrender.com/mcp` (hosted).
