PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS trips (
    trip_id TEXT PRIMARY KEY,
    destination TEXT NOT NULL,
    budget_paise INTEGER NOT NULL CHECK (budget_paise >= 0),
    itinerary_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS itinerary_items (
    item_id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(trip_id),
    category TEXT NOT NULL CHECK (category IN ('FLIGHT', 'TRAIN', 'BUS', 'HOTEL', 'ACTIVITY', 'TRANSFER')),
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PROPOSED', 'HELD', 'CONFIRMED', 'MODIFIED', 'CANCELLED', 'EXPIRED')),
    price_paise INTEGER NOT NULL CHECK (price_paise >= 0),
    cancel_fee_bps INTEGER NOT NULL DEFAULT 0,
    start_iso TEXT NOT NULL,
    end_iso TEXT NOT NULL,
    pnr TEXT,
    hold_expires_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id TEXT NOT NULL REFERENCES trips(trip_id),
    item_id TEXT REFERENCES itinerary_items(item_id),
    idempotency_key TEXT NOT NULL UNIQUE,
    entry_type TEXT NOT NULL CHECK (entry_type IN (
        'BUDGET_INIT',
        'BUDGET_ADJUST',
        'HOLD',
        'HOLD_RELEASE',
        'BOOK_DEBIT',
        'MODIFY_DEBIT',
        'MODIFY_REFUND',
        'CANCEL_REFUND',
        'CANCEL_FEE'
    )),
    amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS ledger_entries_no_update
BEFORE UPDATE ON ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'ledger_entries is append-only');
END;

CREATE TRIGGER IF NOT EXISTS ledger_entries_no_delete
BEFORE DELETE ON ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'ledger_entries is append-only');
END;

CREATE TABLE IF NOT EXISTS rejection_notes (
    note_id INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id TEXT NOT NULL REFERENCES trips(trip_id),
    category TEXT NOT NULL,
    constraint_type TEXT NOT NULL CHECK (constraint_type IN ('hard_filter', 'soft_penalty')),
    field TEXT NOT NULL,
    operator TEXT NOT NULL,
    value_json TEXT NOT NULL,
    raw_quote TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS travelers (
    traveler_id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(trip_id),
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    split_weight INTEGER NOT NULL DEFAULT 1,
    max_personal_budget_paise INTEGER,
    preferences_json TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS item_participants (
    item_id TEXT NOT NULL REFERENCES itinerary_items(item_id),
    traveler_id TEXT NOT NULL REFERENCES travelers(traveler_id),
    PRIMARY KEY (item_id, traveler_id)
);

CREATE TABLE IF NOT EXISTS email_receipts (
    receipt_id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(trip_id),
    recipient_email TEXT NOT NULL,
    provider_message_id TEXT,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS category_budgets (
    trip_id TEXT NOT NULL REFERENCES trips(trip_id),
    category TEXT NOT NULL CHECK (category IN ('FLIGHT', 'TRAIN', 'BUS', 'HOTEL', 'ACTIVITY', 'TRANSFER')),
    max_budget_paise INTEGER NOT NULL CHECK (max_budget_paise >= 0),
    PRIMARY KEY (trip_id, category)
);
