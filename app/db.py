"""SQLite connection management and schema for the offline settlement API."""
from __future__ import annotations

import os
import sqlite3
import threading

DEFAULT_DB_PATH = os.environ.get("SETTLEMENT_DB", "settlement.db")

_LOCK = threading.RLock()
_conn: sqlite3.Connection | None = None
_db_path: str = DEFAULT_DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    amount INTEGER NOT NULL,              -- original principal, integer token units
    entry_block INTEGER NOT NULL,         -- stake becomes effective from this block
    stake_balance INTEGER NOT NULL,       -- current balance still in staking
    created_block INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS unstakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stake_id INTEGER NOT NULL REFERENCES stakes(id),
    amount INTEGER NOT NULL,              -- requested withdrawal amount
    applied_block INTEGER NOT NULL,       -- leaves staking from this block
    payable_block INTEGER NOT NULL,       -- applied_block + 5
    pending_pay INTEGER NOT NULL,         -- unpaid balance (reduced by slashing / payout)
    paid INTEGER NOT NULL DEFAULT 0,      -- amount already paid out
    paid_block INTEGER                    -- set once the ticket is paid (even if paid == 0)
);

CREATE TABLE IF NOT EXISTS slashes (
    slash_uid TEXT PRIMARY KEY,           -- operator-supplied unique slash number
    fault_block INTEGER NOT NULL,
    registered_block INTEGER NOT NULL,
    percent INTEGER NOT NULL,
    total_slashed INTEGER NOT NULL,
    response_json TEXT NOT NULL           -- cached original result for idempotent replay
);

CREATE TABLE IF NOT EXISTS slash_stake_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slash_uid TEXT NOT NULL,
    stake_id INTEGER NOT NULL,
    base INTEGER NOT NULL,                -- in-staking + eligible pending balance at fault
    slash_amount INTEGER NOT NULL,
    from_pending INTEGER NOT NULL,
    from_staked INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS slash_unstake_hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slash_uid TEXT NOT NULL,
    unstake_id INTEGER NOT NULL,
    amount INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_unstakes_stake ON unstakes(stake_id);
CREATE INDEX IF NOT EXISTS idx_hits_slash ON slash_unstake_hits(slash_uid);
"""


def init_db(path: str | None = None) -> sqlite3.Connection:
    """Open (or reuse) the singleton connection and ensure the schema exists."""
    global _conn, _db_path
    with _LOCK:
        if path is not None:
            _db_path = path
        if _conn is not None:
            return _conn
        conn = sqlite3.connect(_db_path, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('height', '0')"
        )
        _conn = conn
        return conn


def get_conn() -> sqlite3.Connection:
    if _conn is None:
        init_db()
    assert _conn is not None
    return _conn


def get_lock() -> threading.RLock:
    return _LOCK


def reset_connection() -> None:
    """Close the singleton connection (used to simulate a process restart)."""
    global _conn
    with _LOCK:
        if _conn is not None:
            _conn.close()
            _conn = None
