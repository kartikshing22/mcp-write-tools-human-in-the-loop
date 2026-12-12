"""The hotel platform: the system the AI is allowed to change.

This module knows nothing about AI, MCP or approvals. It is the ordinary
business logic you already have. The MCP tools call it, exactly like your
web app does.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from .db import Database


@dataclass(frozen=True)
class Room:
    id: int
    hotel: str
    room_type: str
    description: str
    price_cents: int
    free_cancel_days: int
    available: int


@dataclass(frozen=True)
class Booking:
    id: int
    ref: str
    user_id: str
    hotel: str
    room_type: str
    room_description: str
    check_in: date
    check_out: date
    guests: int
    total_cents: int
    price_cents: int
    free_cancel_days: int
    status: str

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days

    def free_cancel_until(self) -> date:
        return self.check_in - timedelta(days=self.free_cancel_days)


def booking_ref(booking_id: int) -> str:
    return f"BK-{booking_id}"


def parse_ref(ref: str) -> int | None:
    if not ref.upper().startswith("BK-"):
        return None
    try:
        return int(ref[3:])
    except ValueError:
        return None


def euros(cents: int) -> str:
    return f"€{cents / 100:.2f}"


def _room_from_row(row: sqlite3.Row, available: int) -> Room:
    return Room(
        id=row["id"],
        hotel=row["hotel"],
        room_type=row["room_type"],
        description=row["description"],
        price_cents=row["price_cents"],
        free_cancel_days=row["free_cancel_days"],
        available=available,
    )


def _available(conn: sqlite3.Connection, room_id: int, total: int, check_in: date, check_out: date) -> int:
    # Two stays overlap when one starts before the other ends.
    taken = conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE room_id = ? AND status = 'confirmed'"
        " AND check_in < ? AND check_out > ?",
        (room_id, check_out.isoformat(), check_in.isoformat()),
    ).fetchone()[0]
    return max(total - taken, 0)


_ROOM_QUERY = (
    "SELECT r.id, h.name AS hotel, r.room_type, r.description, r.price_cents,"
    " r.total_rooms, r.free_cancel_days FROM rooms r JOIN hotels h ON h.id = r.hotel_id"
)


def search_rooms(db: Database, check_in: date, check_out: date, hotel: str | None = None) -> list[Room]:
    with db.read() as conn:
        sql, params = _ROOM_QUERY, []
        if hotel:
            sql += " WHERE lower(h.name) = lower(?)"
            params.append(hotel)
        sql += " ORDER BY h.name, r.price_cents"
        rows = conn.execute(sql, params).fetchall()
        return [
            _room_from_row(row, _available(conn, row["id"], row["total_rooms"], check_in, check_out))
            for row in rows
        ]


def find_room(
    db: Database,
    hotel: str,
    room_type: str,
    check_in: date,
    check_out: date,
    conn: sqlite3.Connection | None = None,
) -> Room | None:
    """The room type if at least one is free for the whole stay, else None."""

    def run(c: sqlite3.Connection) -> Room | None:
        row = c.execute(
            _ROOM_QUERY + " WHERE lower(h.name) = lower(?) AND r.room_type = ?",
            (hotel, room_type),
        ).fetchone()
        if row is None:
            return None
        available = _available(c, row["id"], row["total_rooms"], check_in, check_out)
        return _room_from_row(row, available) if available > 0 else None

    if conn is not None:
        return run(conn)
    with db.read() as c:
        return run(c)


def hotel_exists(db: Database, hotel: str) -> bool:
    with db.read() as conn:
        return conn.execute("SELECT 1 FROM hotels WHERE lower(name) = lower(?)", (hotel,)).fetchone() is not None


def card_last4(db: Database, user_id: str) -> str | None:
    with db.read() as conn:
        row = conn.execute("SELECT last4 FROM cards WHERE user_id = ?", (user_id,)).fetchone()
        return row["last4"] if row else None


def set_price(db: Database, hotel: str, room_type: str, price_cents: int) -> None:
    """Used by the demo and tests to show the 'price changed' check."""
    with db.tx() as conn:
        conn.execute(
            "UPDATE rooms SET price_cents = ? WHERE room_type = ?"
            " AND hotel_id = (SELECT id FROM hotels WHERE lower(name) = lower(?))",
            (price_cents, room_type, hotel),
        )


def create_booking(
    db: Database,
    *,
    user_id: str,
    hotel: str,
    room_type: str,
    check_in: date,
    check_out: date,
    guests: int,
    expected_total_cents: int,
    idempotency_key: str,
) -> Booking:
    """Book the room and charge the saved card, in one transaction.

    `expected_total_cents` is the total the user approved. If the price is
    different now, nothing is booked. `idempotency_key` makes the charge safe
    to repeat: the same key never charges twice.
    """
    with db.tx() as conn:
        # Same key already used: return the booking it made, charge nothing.
        existing = conn.execute(
            "SELECT booking_id FROM payments WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if existing:
            return _get_booking(conn, existing["booking_id"])

        room = find_room(db, hotel, room_type, check_in, check_out, conn=conn)
        if room is None:
            raise ValueError(f"No {room_type} room is free at {hotel} for those dates")
        total = room.price_cents * (check_out - check_in).days
        if total != expected_total_cents:
            raise ValueError(
                f"The price changed from {euros(expected_total_cents)} to {euros(total)}"
            )

        cur = conn.execute(
            "INSERT INTO bookings (user_id, room_id, check_in, check_out, guests, total_cents)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, room.id, check_in.isoformat(), check_out.isoformat(), guests, total),
        )
        booking_id = cur.lastrowid
        conn.execute(
            "INSERT INTO payments (user_id, booking_id, kind, amount_cents, idempotency_key)"
            " VALUES (?, ?, 'charge', ?, ?)",
            (user_id, booking_id, total, idempotency_key),
        )
        return _get_booking(conn, booking_id)


def refund_for(booking: Booking, today: date) -> int:
    """Full refund until the free-cancellation date, then one night is kept."""
    if today <= booking.free_cancel_until():
        return booking.total_cents
    return max(booking.total_cents - booking.price_cents, 0)


def cancel_booking(
    db: Database,
    *,
    user_id: str,
    booking_id: int,
    expected_refund_cents: int,
    today: date,
    idempotency_key: str,
) -> Booking:
    with db.tx() as conn:
        existing = conn.execute(
            "SELECT booking_id FROM payments WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if existing:
            return _get_booking(conn, existing["booking_id"])

        booking = _get_booking(conn, booking_id)
        if booking is None or booking.user_id != user_id:
            raise ValueError("Booking not found")
        if booking.status != "confirmed":
            raise ValueError(f"Booking {booking.ref} is already {booking.status}")
        refund = refund_for(booking, today)
        if refund != expected_refund_cents:
            raise ValueError(
                f"The refund changed from {euros(expected_refund_cents)} to {euros(refund)}"
            )

        conn.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
        conn.execute(
            "INSERT INTO payments (user_id, booking_id, kind, amount_cents, idempotency_key)"
            " VALUES (?, ?, 'refund', ?, ?)",
            (user_id, booking_id, refund, idempotency_key),
        )
        return _get_booking(conn, booking_id)


_BOOKING_QUERY = (
    "SELECT b.*, h.name AS hotel, r.room_type, r.description, r.price_cents, r.free_cancel_days"
    " FROM bookings b JOIN rooms r ON r.id = b.room_id JOIN hotels h ON h.id = r.hotel_id"
)


def _booking_from_row(row: sqlite3.Row) -> Booking:
    return Booking(
        id=row["id"],
        ref=booking_ref(row["id"]),
        user_id=row["user_id"],
        hotel=row["hotel"],
        room_type=row["room_type"],
        room_description=row["description"],
        check_in=date.fromisoformat(row["check_in"]),
        check_out=date.fromisoformat(row["check_out"]),
        guests=row["guests"],
        total_cents=row["total_cents"],
        price_cents=row["price_cents"],
        free_cancel_days=row["free_cancel_days"],
        status=row["status"],
    )


def _get_booking(conn: sqlite3.Connection, booking_id: int) -> Booking | None:
    row = conn.execute(_BOOKING_QUERY + " WHERE b.id = ?", (booking_id,)).fetchone()
    return _booking_from_row(row) if row else None


def get_booking(db: Database, booking_id: int) -> Booking | None:
    with db.read() as conn:
        return _get_booking(conn, booking_id)


def list_bookings(db: Database, user_id: str) -> list[Booking]:
    with db.read() as conn:
        rows = conn.execute(
            _BOOKING_QUERY + " WHERE b.user_id = ? ORDER BY b.id", (user_id,)
        ).fetchall()
        return [_booking_from_row(row) for row in rows]


def count_bookings(db: Database) -> int:
    with db.read() as conn:
        return conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]


def count_charges(db: Database, user_id: str) -> int:
    with db.read() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM payments WHERE user_id = ? AND kind = 'charge'", (user_id,)
        ).fetchone()[0]
