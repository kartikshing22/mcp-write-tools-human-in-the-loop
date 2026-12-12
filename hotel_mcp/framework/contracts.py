"""What a tool is, and what a preview is.

A write tool is just two functions: `preview` (what would change, writes
nothing) and `handler` (does the change). The dispatcher and the approve
route do everything else, so adding a new write tool is small and safe.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

from ..auth import WRITE_SCOPE, Caller
from ..db import Database


class Refused(Exception):
    """The request can't go ahead. The message is safe to show the user and model."""


@dataclass(frozen=True)
class Change:
    field: str
    after: str
    before: Optional[str] = None


@dataclass(frozen=True)
class Preview:
    title: str
    changes: list[Change]
    side_effects: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Values the handler needs to check again at commit, such as the approved
    # total. Not shown to the user, but part of the fingerprint.
    commit_checks: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("commit_checks")
        return data

    def fingerprint(self) -> str:
        """A hash of everything the user agreed to. If any of it changes, the
        approval no longer matches and the commit is refused."""
        payload = json.dumps(asdict(self), sort_keys=True, default=str)
        return hashlib.sha256(payload.encode()).hexdigest()

    @classmethod
    def from_dict(cls, data: dict) -> "Preview":
        return cls(
            title=data["title"],
            changes=[Change(**c) for c in data["changes"]],
            side_effects=list(data.get("side_effects", [])),
            warnings=list(data.get("warnings", [])),
            commit_checks=dict(data.get("commit_checks", {})),
        )


@dataclass(frozen=True)
class ToolContext:
    caller: Caller
    db: Database
    # Set only when a write runs after approval: the approval id. Pass it on to
    # anything that must not happen twice, such as a payment.
    idempotency_key: Optional[str] = None
    # The preview the user approved (for write tools at commit time).
    approved: Optional[Preview] = None


PreviewFn = Callable[[dict, ToolContext], Preview]
HandlerFn = Callable[[dict, ToolContext], dict]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    handler: HandlerFn
    preview: Optional[PreviewFn] = None
    mutation: bool = False
    requires_confirmation: Optional[bool] = None  # None means "same as mutation"
    destructive: bool = False
    required_scope: str = "bookings:read"
    required_permission: Optional[str] = None

    def __post_init__(self) -> None:
        # These checks run at import time, so a badly declared tool never ships.
        if self.input_schema.get("additionalProperties") is not False:
            raise ValueError(f"{self.name}: input_schema must set additionalProperties: false")
        if "confirmation_id" in self.input_schema.get("properties", {}):
            raise ValueError(f"{self.name}: tools must never accept a confirmation_id")
        if self.mutation and self.required_scope != WRITE_SCOPE:
            raise ValueError(f"{self.name}: write tools must require {WRITE_SCOPE}")
        if self.needs_approval and self.preview is None:
            raise ValueError(f"{self.name}: a tool that needs approval must have a preview")
        if self.mutation and not self.needs_approval:
            # Writes without a human are a separate, later step (see the README,
            # "Automatic approval later"). Until that exists, refuse to load.
            raise ValueError(f"{self.name}: every write tool must require approval in this example")

    @property
    def needs_approval(self) -> bool:
        if self.requires_confirmation is None:
            return self.mutation
        return self.requires_confirmation
