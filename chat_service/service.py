"""The chat service: sits between the user, the model and the MCP server.

What it does:
1. Sends the user's message to the model, with the tools from the MCP server.
2. Runs the model's tool calls on the MCP server (with an `mcp` token).
3. When a tool returns "confirmation_required", it keeps the pending approval
   and gives the UI a card to draw. The model's turn ends there.
4. When the user clicks a button, the UI sends a structured decision. The
   service checks it matches a pending approval, calls the approve or cancel
   route with the user's own `web` token, and tells the model the outcome.

What it never does:
- It never retries a tool call. A retry after a lost connection could repeat
  a write. (Only the approve route writes here, and it is safe to repeat,
  but a retry layer that "knows no tool writes" is how duplicates start.)
- It never treats typed text such as "/approve c_123" as approval. Only
  `decide()` approves, and only a button click calls it.
- It never gives the model the web token.
"""

from __future__ import annotations

import json
import textwrap
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from .model import SYSTEM_PROMPT, Model

MAX_MODEL_STEPS = 8


@dataclass
class ApprovalCard:
    """What the UI draws: exactly what will change, plus Approve and Cancel."""

    confirmation_id: str
    tool: str
    expires_at: str
    preview: dict

    def render(self) -> str:
        width = 60
        lines = [self.preview["title"], ""]
        for change in self.preview["changes"]:
            before = f"{change['before']} → " if change.get("before") else ""
            lines.append(f"{change['field']:<8} {before}{change['after']}")
        if self.preview.get("side_effects"):
            lines.append("")
            lines += [f"• {item}" for item in self.preview["side_effects"]]
        if self.preview.get("warnings"):
            lines += [f"⚠ {item}" for item in self.preview["warnings"]]
        lines += ["", f"[ Approve ]   [ Cancel ]     expires {self.expires_at}"]
        border = "─" * (width + 2)
        body = []
        for line in lines:
            for part in textwrap.wrap(line, width, subsequent_indent="  ") or [""]:
                body.append(f"│ {part:<{width}} │")
        return "\n".join([f"┌{border}┐", *body, f"└{border}┘"])


@dataclass
class ChatTurn:
    text: str
    cards: list[ApprovalCard] = field(default_factory=list)


class ChatService:
    def __init__(self, server_url: str, mcp_token: str, web_token: str, model: Model):
        self.server_url = server_url.rstrip("/")
        self._mcp_token = mcp_token
        self._web_token = web_token  # the user's login; never sent to the model
        self.model = model
        self.messages: list[dict] = []
        self.pending: dict[str, ApprovalCard] = {}
        self._stack = AsyncExitStack()
        self._mcp: Client | None = None
        self._tools: list[dict] = []
        self._http: httpx2.AsyncClient | None = None

    async def __aenter__(self) -> "ChatService":
        mcp_http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {self._mcp_token}"})
        transport = streamable_http_client(f"{self.server_url}/mcp", http_client=mcp_http)
        self._mcp = await self._stack.enter_async_context(Client(transport))
        self._http = await self._stack.enter_async_context(httpx2.AsyncClient(timeout=30))
        listed = await self._mcp.list_tools()
        # Give the model exactly the tools this caller may use.
        self._tools = [
            {"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
            for t in listed.tools
        ]
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._stack.aclose()

    @property
    def tool_names(self) -> list[str]:
        return [t["name"] for t in self._tools]

    # ------------------------------------------------------------------ chat

    async def send(self, user_text: str) -> ChatTurn:
        """A message the user typed. Typed text never approves anything."""
        self.messages.append({"role": "user", "content": user_text})
        return await self._run_model()

    async def decide(self, confirmation_id: str, approved: bool) -> ChatTurn:
        """A button click from the approval card.

        The UI sends {"confirmationId": ..., "approved": true/false}. This is
        the only path that can approve, and it uses the user's own login.
        """
        card = self.pending.pop(confirmation_id, None)
        if card is None:
            return ChatTurn(text="That approval is no longer pending.")

        action = "approve" if approved else "cancel"
        response = await self._http.post(
            f"{self.server_url}/approvals/{confirmation_id}/{action}",
            headers={"Authorization": f"Bearer {self._web_token}"},
        )
        outcome = response.json()

        # Tell the model only the outcome. It never sees the token or the route.
        note = (
            f"[Message from the app, not typed by the user] The user clicked "
            f"{'Approve' if approved else 'Cancel'} on {card.tool} ({confirmation_id}). "
            f"Outcome: {json.dumps(outcome)}"
        )
        self.messages.append({"role": "user", "content": note})
        turn = await self._run_model()
        turn.text = turn.text or json.dumps(outcome)
        return turn

    # ------------------------------------------------------------- internals

    async def _call_tool(self, name: str, args: dict) -> tuple[dict, bool]:
        try:
            result = await self._mcp.call_tool(name, args)
        except Exception as exc:  # no retry, on purpose
            return {"status": "unknown", "error": f"Tool call failed and was not retried: {exc}"}, True
        data = result.structured_content
        if data is None:
            text_parts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
            data = {"result": "\n".join(text_parts)}
        return data, bool(result.is_error)

    async def _run_model(self) -> ChatTurn:
        texts: list[str] = []
        cards: list[ApprovalCard] = []

        for _ in range(MAX_MODEL_STEPS):
            response = await self.model.respond(SYSTEM_PROMPT, self.messages, self._tools)
            # Append the content unchanged (it can include thinking blocks).
            self.messages.append({"role": "assistant", "content": response.content})
            texts += [b.text for b in response.content if b.type == "text" and b.text]

            if response.stop_reason == "refusal":
                texts.append("(The model declined this request.)")
                break
            if response.stop_reason == "pause_turn":
                continue

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                break

            results = []
            for block in tool_uses:
                data, is_error = await self._call_tool(block.name, dict(block.input))
                if data.get("status") == "confirmation_required":
                    card = ApprovalCard(
                        confirmation_id=data["confirmation_id"],
                        tool=block.name,
                        expires_at=data["expires_at"],
                        preview=data["preview"],
                    )
                    self.pending[card.confirmation_id] = card
                    cards.append(card)
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(data),
                        "is_error": is_error,
                    }
                )
            # All results of one step go back in one message.
            self.messages.append({"role": "user", "content": results})

        return ChatTurn(text="\n".join(texts), cards=cards)
