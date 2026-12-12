"""Booking tools.

Read tools: `search_rooms`, `list_my_bookings`.
Write tools: `create_booking`, `cancel_booking`.

Each write tool is a `preview` (what would change, writes nothing) and a
`handler` (makes the change, only ever called by the approve route). That is
all a new write tool needs. The same shape works for create_project,
update_car_listing, invite_user and so on.
"""

from __future__ import annotations

from datetime import date

from .. import booking_api as api
from ..auth import READ_SCOPE, WRITE_SCOPE
from ..framework.contracts import Change, Preview, Refused, Tool, ToolContext

MAX_NIGHTS = 30
ROOM_CAPACITY = {"single": 1, "double": 2, "suite": 4}


def _dates(args: dict) -> tuple[date, date]:
    try:
        check_in = date.fromisoformat(args["check_in"])
        check_out = date.fromisoformat(args["check_out"])
    except ValueError as exc:
        raise Refused("Dates must look like 2027-03-12") from exc
    nights = (check_out - check_in).days
    if nights < 1:
        raise Refused("Check-out must be after check-in")
    if nights > MAX_NIGHTS:
        raise Refused(f"A booking can be at most {MAX_NIGHTS} nights")
    if check_in < date.today():
        raise Refused("Check-in can't be in the past")
    return check_in, check_out


def _stay(check_in: date, check_out: date) -> str:
    nights = (check_out - check_in).days
    return f"{check_in:%d %b %Y} → {check_out:%d %b %Y} ({nights} night{'s' if nights != 1 else ''})"


# --------------------------------------------------------------------- reads


def _search_rooms(args: dict, ctx: ToolContext) -> dict:
    check_in, check_out = _dates(args)
    rooms = api.search_rooms(ctx.db, check_in, check_out, args.get("hotel"))
    nights = (check_out - check_in).days
    return {
        "nights": nights,
        "rooms": [
            {
                "hotel": room.hotel,
                "room_type": room.room_type,
                "description": room.description,
                "price_per_night": api.euros(room.price_cents),
                "total": api.euros(room.price_cents * nights),
                "available": room.available,
                "max_guests": ROOM_CAPACITY.get(room.room_type),
            }
            for room in rooms
        ],
    }


SEARCH_ROOMS = Tool(
    name="search_rooms",
    description="Find hotel rooms that are free for the given dates, with prices.",
    input_schema={
        "type": "object",
        "properties": {
            "check_in": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
            "check_out": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
            "hotel": {"type": "string", "description": "Optional hotel name"},
        },
        "required": ["check_in", "check_out"],
        "additionalProperties": False,
    },
    handler=_search_rooms,
    required_scope=READ_SCOPE,
    required_permission="bookings:read",
)


def _list_my_bookings(args: dict, ctx: ToolContext) -> dict:
    bookings = api.list_bookings(ctx.db, ctx.caller.user_id)
    return {
        "bookings": [
            {
                "booking_id": b.ref,
                "hotel": b.hotel,
                "room": b.room_description,
                "dates": _stay(b.check_in, b.check_out),
                "guests": b.guests,
                "total": api.euros(b.total_cents),
                "status": b.status,
            }
            for b in bookings
        ]
    }


LIST_MY_BOOKINGS = Tool(
    name="list_my_bookings",
    description="List the current user's bookings.",
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    handler=_list_my_bookings,
    required_scope=READ_SCOPE,
    required_permission="bookings:read",
)


# ------------------------------------------------------------ create_booking


def _preview_create_booking(args: dict, ctx: ToolContext) -> Preview:
    check_in, check_out = _dates(args)
    hotel, room_type, guests = args["hotel"], args["room_type"], args["guests"]

    if not api.hotel_exists(ctx.db, hotel):
        raise Refused(f"There is no hotel called {hotel}")
    if guests > ROOM_CAPACITY[room_type]:
        raise Refused(f"A {room_type} room fits at most {ROOM_CAPACITY[room_type]} guests")

    room = api.find_room(ctx.db, hotel, room_type, check_in, check_out)
    if room is None:
        raise Refused(f"No {room_type} room is free at {hotel} for those dates")

    total = room.price_cents * (check_out - check_in).days
    last4 = api.card_last4(ctx.db, ctx.caller.user_id)
    if last4 is None:
        raise Refused("You have no saved card. Add one in the app first.")

    free_until = date.fromordinal(check_in.toordinal() - room.free_cancel_days)
    return Preview(
        title=f"Book a {room_type} room at {room.hotel}",
        changes=[
            Change("Hotel", after=room.hotel),
            Change("Room", after=room.description),
            Change("Dates", after=_stay(check_in, check_out)),
            Change("Guests", after=str(guests)),
            Change("Total", after=api.euros(total)),
        ],
        side_effects=[f"Your saved card ending {last4} will be charged {api.euros(total)}"],
        warnings=[
            f"Free cancellation until {free_until:%d %b %Y}; after that, 1 night "
            f"({api.euros(room.price_cents)}) is not refunded"
        ],
        commit_checks={"total_cents": total},
    )


def _create_booking(args: dict, ctx: ToolContext) -> dict:
    check_in, check_out = _dates(args)
    try:
        booking = api.create_booking(
            ctx.db,
            # Named fields only. Never pass **args: the model could set any field.
            user_id=ctx.caller.user_id,
            hotel=args["hotel"],
            room_type=args["room_type"],
            check_in=check_in,
            check_out=check_out,
            guests=args["guests"],
            expected_total_cents=ctx.approved.commit_checks["total_cents"],
            idempotency_key=ctx.idempotency_key,
        )
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    return {
        "object": f"Booking#{booking.ref}",
        "booking_id": booking.ref,
        "hotel": booking.hotel,
        "dates": _stay(booking.check_in, booking.check_out),
        "total": api.euros(booking.total_cents),
    }


CREATE_BOOKING = Tool(
    name="create_booking",
    description=(
        "Book a hotel room and charge the user's saved card. This does NOT book "
        "anything by itself: it returns a preview, and the user approves or "
        "cancels it in the app."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "hotel": {"type": "string"},
            "room_type": {"type": "string", "enum": ["single", "double", "suite"]},
            "check_in": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
            "check_out": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
            "guests": {"type": "integer", "minimum": 1, "maximum": 4},
        },
        "required": ["hotel", "room_type", "check_in", "check_out", "guests"],
        "additionalProperties": False,
    },
    preview=_preview_create_booking,
    handler=_create_booking,
    mutation=True,  # requires_confirmation defaults to True for writes
    destructive=False,
    required_scope=WRITE_SCOPE,
    required_permission="bookings:write",
)


# ------------------------------------------------------------ cancel_booking


def _load_own_booking(args: dict, ctx: ToolContext) -> api.Booking:
    booking_id = api.parse_ref(args["booking_id"])
    booking = api.get_booking(ctx.db, booking_id) if booking_id else None
    # Someone else's booking looks exactly like a missing one.
    if booking is None or booking.user_id != ctx.caller.user_id:
        raise Refused(f"Booking {args['booking_id']} not found")
    if booking.status != "confirmed":
        raise Refused(f"Booking {booking.ref} is already {booking.status}")
    return booking


def _preview_cancel_booking(args: dict, ctx: ToolContext) -> Preview:
    booking = _load_own_booking(args, ctx)
    today = date.today()
    refund = api.refund_for(booking, today)
    last4 = api.card_last4(ctx.db, ctx.caller.user_id) or "????"

    warnings = ["This can't be undone. The room may be booked by someone else."]
    if refund < booking.total_cents:
        warnings.insert(
            0,
            f"The free-cancellation date ({booking.free_cancel_until():%d %b %Y}) has passed: "
            f"{api.euros(booking.total_cents - refund)} is not refunded",
        )
    return Preview(
        title=f"Cancel booking {booking.ref} at {booking.hotel}",
        changes=[
            Change("Status", before="confirmed", after="cancelled"),
            Change("Room", after=booking.room_description),
            Change("Dates", after=_stay(booking.check_in, booking.check_out)),
            Change("Refund", after=api.euros(refund)),
        ],
        side_effects=[f"{api.euros(refund)} will be refunded to your card ending {last4}"],
        warnings=warnings,
        commit_checks={"refund_cents": refund, "today": today.isoformat()},
    )


def _cancel_booking(args: dict, ctx: ToolContext) -> dict:
    booking = _load_own_booking(args, ctx)
    try:
        cancelled = api.cancel_booking(
            ctx.db,
            user_id=ctx.caller.user_id,
            booking_id=booking.id,
            expected_refund_cents=ctx.approved.commit_checks["refund_cents"],
            today=date.fromisoformat(ctx.approved.commit_checks["today"]),
            idempotency_key=ctx.idempotency_key,
        )
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    return {
        "object": f"Booking#{cancelled.ref}",
        "booking_id": cancelled.ref,
        "status": cancelled.status,
        "refund": api.euros(ctx.approved.commit_checks["refund_cents"]),
    }


CANCEL_BOOKING = Tool(
    name="cancel_booking",
    description=(
        "Cancel one of the user's bookings and refund the card. Returns a preview; "
        "the user approves or cancels it in the app."
    ),
    input_schema={
        "type": "object",
        "properties": {"booking_id": {"type": "string", "description": "For example BK-10001"}},
        "required": ["booking_id"],
        "additionalProperties": False,
    },
    preview=_preview_cancel_booking,
    handler=_cancel_booking,
    mutation=True,
    destructive=True,
    required_scope=WRITE_SCOPE,
    required_permission="bookings:write",
)


TOOLS: list[Tool] = [SEARCH_ROOMS, LIST_MY_BOOKINGS, CREATE_BOOKING, CANCEL_BOOKING]
