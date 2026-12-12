"""Chat with Claude in the terminal, with approval cards.

    python -m chat_service.cli --user alice

Needs the server running (python -m hotel_mcp.server) and Claude credentials
(`ant auth login`, or ANTHROPIC_API_KEY).

The terminal stands in for your app's UI: when a card appears, you press a or
c, and that becomes the structured decision. Typing "/approve ..." in the chat
is just a message and approves nothing. Try it.
"""

from __future__ import annotations

import argparse
import asyncio

from hotel_mcp.auth import MCP_AUDIENCE, USERS, WEB_AUDIENCE, issue_token
from hotel_mcp.config import Settings

from .model import DEFAULT_MODEL, ClaudeModel
from .service import ChatService, ChatTurn


def show(turn: ChatTurn) -> list:
    if turn.text:
        print(f"\nassistant: {turn.text}\n")
    for card in turn.cards:
        print(card.render())
    return turn.cards


async def ask_for_decisions(service: ChatService, cards: list) -> None:
    for card in cards:
        while card.confirmation_id in service.pending:
            choice = (await asyncio.to_thread(input, "[a]pprove / [c]ancel / [l]ater? ")).strip().lower()
            if choice in {"a", "approve"}:
                more = show(await service.decide(card.confirmation_id, approved=True))
                await ask_for_decisions(service, more)
            elif choice in {"c", "cancel"}:
                more = show(await service.decide(card.confirmation_id, approved=False))
                await ask_for_decisions(service, more)
            elif choice in {"l", "later"}:
                print("(The card stays open until it expires.)")
                return


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--user", default="alice", choices=sorted(USERS))
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()

    settings = Settings.from_env()
    # Demo only: in a real app the chat service gets these from the user's
    # session. The web token is the user's login; the model never sees it.
    mcp_token = issue_token(settings, args.user, MCP_AUDIENCE, client_id="chat-service")
    web_token = issue_token(settings, args.user, WEB_AUDIENCE, client_id="web-app")

    async with ChatService(settings.public_url, mcp_token, web_token, ClaudeModel(args.model)) as service:
        print(f"Signed in as {args.user}. Tools: {', '.join(service.tool_names)}")
        print("Try: 'Book me a double room at Seaview Hotel for 2 people, 12 to 14 March 2027'")
        print("Ctrl+C to quit.\n")
        while True:
            text = (await asyncio.to_thread(input, "you: ")).strip()
            if not text:
                continue
            cards = show(await service.send(text))
            await ask_for_decisions(service, cards)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        print()
