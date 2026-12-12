"""The model the chat service talks to.

`ClaudeModel` calls Claude through the Anthropic SDK. `ScriptedModel` replays
fixed steps, so the tests and the offline demo run without an API key.
Both return an object with `.content` (blocks) and `.stop_reason`.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Protocol

DEFAULT_MODEL = "claude-opus-5-5"

SYSTEM_PROMPT = """You are the booking assistant for a hotel app.

How changes work:
- search_rooms and list_my_bookings only read data.
- create_booking and cancel_booking never change anything by themselves. They
  return a preview with status "confirmation_required". The app then shows the
  user a card with Approve and Cancel buttons.
- You cannot approve. Never tell the user to type "approve"; they use the buttons.
- After a preview, describe it briefly (what, dates, total, warnings) and say
  the user can approve it in the card. Do not say it is booked or cancelled.
- You will get a message from the app with the outcome after the user decides.
  Only then confirm what happened, using the booking id from the result.
- If a tool is refused, explain why in plain words and suggest what to do.

Ask for any missing detail (hotel, room type, dates, number of guests) before
calling create_booking. Dates are YYYY-MM-DD."""


class Model(Protocol):
    async def respond(self, system: str, messages: list[dict], tools: list[dict]) -> Any: ...


class ClaudeModel:
    """Claude via the Anthropic SDK.

    Credentials: run `ant auth login`, or set ANTHROPIC_API_KEY.
    """

    def __init__(self, model: str = DEFAULT_MODEL):
        import anthropic  # imported here so tests don't need it

        self.model = model
        self.client = anthropic.AsyncAnthropic()

    async def respond(self, system: str, messages: list[dict], tools: list[dict]) -> Any:
        return await self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,
            output_config={"effort": "medium"},
            # If a safety classifier declines, retry on a fallback model inside
            # the same call instead of failing the turn.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )


# ---------------------------------------------------------------- scripted


def text(value: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=value)


_ids = itertools.count(1)


def tool_use(name: str, args: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=f"toolu_{next(_ids):04d}", name=name, input=args)


@dataclass
class ScriptedModel:
    """Returns the next scripted response on every call.

    Each step is a list of blocks. A step with a tool_use ends with
    stop_reason "tool_use"; a text-only step ends the turn.
    """

    steps: list[list[SimpleNamespace]] = field(default_factory=list)
    seen: list[list[dict]] = field(default_factory=list)

    def add(self, *blocks: SimpleNamespace) -> "ScriptedModel":
        self.steps.append(list(blocks))
        return self

    async def respond(self, system: str, messages: list[dict], tools: list[dict]) -> Any:
        self.seen.append(list(messages))
        blocks = self.steps.pop(0) if self.steps else [text("(no more scripted steps)")]
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
        return SimpleNamespace(content=blocks, stop_reason=stop)
