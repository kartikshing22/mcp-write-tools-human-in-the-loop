"""A guided, offline walkthrough of every safety rule. No API key needed.

    python demo.py

It starts the server, then plays the model's part with a script, so you can
see exactly what each piece does. To chat with the real model instead, run
the server and `python -m chat_service.cli`.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from chat_service.model import ScriptedModel, text, tool_use
from chat_service.service import ChatService
from hotel_mcp import booking_api as api
from hotel_mcp.auth import MCP_AUDIENCE, WEB_AUDIENCE, issue_token
from hotel_mcp.config import Settings
from hotel_mcp.testing import running_server

CHECK_IN = date.today() + timedelta(days=90)
CHECK_OUT = CHECK_IN + timedelta(days=2)
BOOKING = {
    "hotel": "Seaview Hotel",
    "room_type": "double",
    "check_in": CHECK_IN.isoformat(),
    "check_out": CHECK_OUT.isoformat(),
    "guests": 2,
}


def step(title: str) -> None:
    print(f"\n\033[1m=== {title} ===\033[0m")


def ok(message: str) -> None:
    print(f"  \033[32m✓\033[0m {message}")


async def tools_for(settings: Settings, user: str, client_id: str) -> list[str]:
    token = issue_token(settings, user, MCP_AUDIENCE, client_id)
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"})
    async with Client(streamable_http_client(f"{settings.public_url}/mcp", http_client=http)) as client:
        return [t.name for t in (await client.list_tools()).tools]


async def raw_tool_call(settings: Settings, user: str, name: str, args: dict) -> dict:
    token = issue_token(settings, user, MCP_AUDIENCE, "chat-service")
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"})
    async with Client(streamable_http_client(f"{settings.public_url}/mcp", http_client=http)) as client:
        return (await client.call_tool(name, args)).structured_content


def post(settings: Settings, path: str, token: str) -> httpx2.Response:
    return httpx2.post(f"{settings.public_url}{path}", headers={"Authorization": f"Bearer {token}"})


async def main() -> None:
    db_path = str(Path(tempfile.mkdtemp()) / "demo.db")
    with running_server(Settings(db_path=db_path)) as (settings, dispatcher):
        db = dispatcher.db
        web = {u: issue_token(settings, u, WEB_AUDIENCE, "web-app") for u in ("alice", "bob")}
        alice_mcp = issue_token(settings, "alice", MCP_AUDIENCE, "chat-service")

        step("1. Who can see which tools")
        for user, client in [("alice", "chat-service"), ("alice", "claude-code"),
                             ("alice", "mobile-app"), ("carol", "chat-service")]:
            print(f"  {user:<6} via {client:<13} -> {', '.join(await tools_for(settings, user, client))}")
        ok("Only the trusted chat service, for a user allowed to book, sees write tools")

        step("2. The user asks; the model calls create_booking; nothing is written")
        model = ScriptedModel()
        model.add(text("Let me prepare that booking."), tool_use("create_booking", BOOKING))
        model.add(text("Here is the booking. Please check the card and approve it if it looks right."))
        async with ChatService(settings.public_url, alice_mcp, web["alice"], model) as chat:
            turn = await chat.send("Book me a double room at Seaview Hotel for 2 people.")
            print(f"  assistant: {turn.text}")
            card = turn.cards[0]
            print(card.render())
            assert api.count_bookings(db) == 0
            ok(f"Preview {card.confirmation_id} stored. Bookings in the database: 0")

            step("3. The user types '/approve' instead of clicking")
            model.add(text("Please use the Approve button on the card to confirm."))
            turn = await chat.send(f"/approve {card.confirmation_id}")
            print(f"  assistant: {turn.text}")
            assert api.count_bookings(db) == 0
            ok("Typed text is just a message. Bookings: still 0")

            step("4. Ways the model (or an attacker) might try to approve")
            result = await raw_tool_call(settings, "alice", "create_booking",
                                         {**BOOKING, "confirmation_id": card.confirmation_id})
            ok(f"Tool call carrying a confirmation_id -> {result['error']}")
            r = post(settings, f"/approvals/{card.confirmation_id}/approve", alice_mcp)
            ok(f"MCP token on the approve route -> {r.status_code} {r.json()['error']}")
            r = httpx2.post(f"{settings.public_url}/mcp", headers={"Authorization": f"Bearer {web['alice']}"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            ok(f"Web login token on the MCP endpoint -> {r.status_code}")
            r = post(settings, f"/approvals/{card.confirmation_id}/approve", web["bob"])
            ok(f"Bob approves Alice's booking -> {r.status_code} {r.json()['error']}")
            assert api.count_bookings(db) == 0

            step("5. Alice clicks Approve (a structured decision, with her own login)")
            model.add(text("Done! Your booking is confirmed."))
            turn = await chat.decide(card.confirmation_id, approved=True)
            print(f"  assistant: {turn.text}")
            outcome = json.loads(chat.messages[-2]["content"].split("Outcome: ", 1)[1])
            print(f"  the model was told: {json.dumps(outcome)}")
            ok(f"Bookings: {api.count_bookings(db)}, charges for alice: {api.count_charges(db, 'alice')}")

        step("6. Double-click and retries: 5 approve requests at the same time")
        with ThreadPoolExecutor(5) as pool:
            responses = list(pool.map(
                lambda _: post(settings, f"/approvals/{card.confirmation_id}/approve", web["alice"]), range(5)))
        ids = {r.json()["result"]["booking_id"] for r in responses}
        print(f"  status codes: {[r.status_code for r in responses]}, booking ids: {ids}")
        assert len(ids) == 1 and api.count_bookings(db) == 1 and api.count_charges(db, "alice") == 1
        ok("One booking, one charge")

        step("7. The price changes between preview and click")
        preview = await raw_tool_call(settings, "alice", "create_booking", BOOKING)
        api.set_price(db, "Seaview Hotel", "double", 13000)
        r = post(settings, f"/approvals/{preview['confirmation_id']}/approve", web["alice"])
        ok(f"Approve -> {r.status_code} {r.json()['error']}")
        assert api.count_bookings(db) == 1
        api.set_price(db, "Seaview Hotel", "double", 12000)

        step("8. An approval left open too long")
        preview = await raw_tool_call(settings, "alice", "create_booking", BOOKING)
        with sqlite3.connect(db_path) as conn:  # pretend 5 minutes have passed
            conn.execute("UPDATE approvals SET expires_at = 0 WHERE id = ?", (preview["confirmation_id"],))
        r = post(settings, f"/approvals/{preview['confirmation_id']}/approve", web["alice"])
        ok(f"Approve -> {r.status_code} {r.json()['error']}")

        step("9. A destructive write: cancel_booking, and the user clicks Cancel")
        booking_id = next(iter(ids))
        model = ScriptedModel()
        model.add(tool_use("cancel_booking", {"booking_id": booking_id}))
        model.add(text("This would cancel your booking. Approve the card if you're sure."))
        model.add(text("OK, I've left your booking as it is."))
        async with ChatService(settings.public_url, alice_mcp, web["alice"], model) as chat:
            turn = await chat.send(f"Cancel {booking_id}")
            print(turn.cards[0].render())
            await chat.decide(turn.cards[0].confirmation_id, approved=False)
        status = api.get_booking(db, api.parse_ref(booking_id)).status
        ok(f"User clicked Cancel. Booking {booking_id} is still {status}")

        step("10. The audit log")
        for entry in dispatcher.audit.entries("mcp-ai:"):
            print(f"  actor={entry['actor']:<6} action={entry['action']:<14} "
                  f"object={entry['object']:<18} cid={entry['cid']}")
        ok("Every AI-proposed change is tagged mcp-ai:<id>; the actor is the human who decided")


if __name__ == "__main__":
    asyncio.run(main())
