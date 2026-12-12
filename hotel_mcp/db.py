"""SQLite storage: the hotel data plus the approval, commit and audit tables.

One file keeps the demo easy to run. In production the booking data lives in
your platform's database, and approvals and commits often live in Redis.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS hotels (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS rooms (
    id                INTEGER PRIMARY KEY,
    hotel_id          INTEGER NOT NULL REFERENCES hotels(id),
    room_type         TEXT NOT NULL,
    description       TEXT NOT NULL,
    price_cents       INTEGER NOT NULL,
    total_rooms       INTEGER NOT NULL,
    free_cancel_days  INTEGER NOT NULL DEFAULT 2,
    UNIQUE (hotel_id, room_type)
);

CREATE TABLE IF NOT EXISTS cards (
    user_id  TEXT PRIMARY KEY,
    last4    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL,
    room_id      INTEGER NOT NULL REFERENCES rooms(id),
    check_in     TEXT NOT NULL,
    check_out    TEXT NOT NULL,
    guests       INTEGER NOT NULL,
    total_cents  INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'confirmed',
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The idempotency key is UNIQUE, so the same approval can never charge twice,
-- even if the process crashes between charging and saving the result.
CREATE TABLE IF NOT EXISTS payments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          TEXT NOT NULL,
    booking_id       INTEGER NOT NULL REFERENCES bookings(id),
    kind             TEXT NOT NULL,           -- 'charge' or 'refund'
    amount_cents     INTEGER NOT NULL,
    idempotency_key  TEXT NOT NULL UNIQUE,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

-- A pending approval: what the user was shown and who may approve it.
CREATE TABLE IF NOT EXISTS approvals (
    id           TEXT PRIMARY KEY,
    tool         TEXT NOT NULL,
    args_json    TEXT NOT NULL,
    user_id      TEXT NOT NULL,
    preview_json TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending | cancelled | committed | unknown
    created_at   REAL NOT NULL,
    expires_at   REAL NOT NULL
);

-- One row per approval that started committing. The PRIMARY KEY is the lock:
-- only the first INSERT wins, so one approval commits at most once.
CREATE TABLE IF NOT EXISTS commits (
    approval_id    TEXT PRIMARY KEY,
    status         TEXT NOT NULL,            -- in_progress | committed | unknown
    response_json  TEXT,
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    actor   TEXT NOT NULL,
    action  TEXT NOT NULL,
    object  TEXT NOT NULL,
    cid     TEXT NOT NULL,
    detail  TEXT
);
"""

SEED_HOTELS = [
    # hotel, room_type, description, price per night (cents), rooms, free-cancel days
    ("Seaview Hotel", "single", "Single, garden view", 8000, 4, 2),
    ("Seaview Hotel", "double", "Double, sea view", 12000, 3, 2),
    ("Seaview Hotel", "suite", "Suite, sea view with balcony", 25000, 1, 7),
    ("City Lodge", "single", "Single, city view", 6000, 5, 1),
    ("City Lodge", "double", "Double, city view", 9000, 4, 1),
]

SEED_CARDS = [("alice", "4242"), ("bob", "1881"), ("carol", "5555")]


class Database:
    def __init__(self, path: str):
        self.path = path

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """A write transaction. Everything inside commits together or not at all."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def init(self, seed: bool = True) -> None:
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            if seed and conn.execute("SELECT COUNT(*) FROM hotels").fetchone()[0] == 0:
                conn.execute("BEGIN")
                for hotel, room_type, desc, price, count, cancel_days in SEED_HOTELS:
                    conn.execute("INSERT OR IGNORE INTO hotels (name) VALUES (?)", (hotel,))
                    hotel_id = conn.execute(
                        "SELECT id FROM hotels WHERE name = ?", (hotel,)
                    ).fetchone()[0]
                    conn.execute(
                        "INSERT INTO rooms (hotel_id, room_type, description, price_cents,"
                        " total_rooms, free_cancel_days) VALUES (?, ?, ?, ?, ?, ?)",
                        (hotel_id, room_type, desc, price, count, cancel_days),
                    )
                conn.executemany("INSERT INTO cards (user_id, last4) VALUES (?, ?)", SEED_CARDS)
                # Start booking numbers at BK-10001.
                conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('bookings', 10000)")
                conn.execute("COMMIT")
        finally:
            conn.close()
