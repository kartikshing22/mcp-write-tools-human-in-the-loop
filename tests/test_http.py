"""End to end over HTTP: real MCP client, real approve route, scripted model."""

from __future__ import annotations

import asyncio

import httpx2
import pytest

from chat_service.model import ScriptedModel, text, tool_use
from chat_service.service import ChatService
from hotel_mcp import booking_api as api
from hotel_mcp.auth import MCP_AUDIENCE, WEB_AUDIENCE, issue_token
from hotel_mcp.testing import running_server

from .conftest import booking_args


@pytest.fixture
def server(settings):
    with running_server(settings) as running:
        yield running


def tokens(settings, user="alice", client_id="chat-service"):
    return (
        issue_token(settings, user, MCP_AUDIENCE, client_id),
        issue_token(settings, user, WEB_AUDIENCE, "web-app"),
    )


def test_tokens_cannot_be_swapped(server):
    settings, _ = server
    mcp_token, web_token = tokens(settings)
    r = httpx2.post(f"{settings.public_url}/approvals/c_x/approve", headers={"Authorization": f"Bearer {mcp_token}"})
    assert r.status_code == 401
    r = httpx2.post(
        f"{settings.public_url}/mcp",
        headers={"Authorization": f"Bearer {web_token}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r.status_code == 401
    r = httpx2.post(f"{settings.public_url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_full_flow_through_the_chat_service(server):
    settings, dispatcher = server
    mcp_token, web_token = tokens(settings)

    async def run():
        model = ScriptedModel()
        model.add(tool_use("create_booking", booking_args()))
        model.add(text("Please approve the card."))
        model.add(text("Please use the button."))  # reply to typed "/approve"
        model.add(text("Booked!"))
        async with ChatService(settings.public_url, mcp_token, web_token, model) as chat:
            assert "create_booking" in chat.tool_names
            turn = await chat.send("Book a double room")
            card = turn.cards[0]
            assert card.preview["changes"][-1] == {"field": "Total", "after": "€240.00", "before": None}
            assert api.count_bookings(dispatcher.db) == 0

            await chat.send(f"/approve {card.confirmation_id}")
            assert api.count_bookings(dispatcher.db) == 0
            assert card.confirmation_id in chat.pending

            turn = await chat.decide(card.confirmation_id, approved=True)
            assert turn.text == "Booked!"
            assert card.confirmation_id not in chat.pending
            assert '"status": "committed"' in chat.messages[-2]["content"]

            # The model never saw the web token.
            assert web_token not in repr(model.seen)

    asyncio.run(run())
    assert api.count_bookings(dispatcher.db) == 1


def test_external_client_sees_only_read_tools(server):
    settings, _ = server
    mcp_token, web_token = tokens(settings, client_id="claude-code")

    async def run():
        async with ChatService(settings.public_url, mcp_token, web_token, ScriptedModel()) as chat:
            return chat.tool_names

    assert asyncio.run(run()) == ["search_rooms", "list_my_bookings"]
