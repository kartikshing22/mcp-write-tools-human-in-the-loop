"""Settings, read from environment variables.

Everything that changes the safety of the system is a setting here, so it
is easy to find and easy to review.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _list(value: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    return tuple(item.strip() for item in value.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    # SQLite file that holds hotels, bookings, approvals, commits and the audit log.
    db_path: str = "hotel.db"

    # Secret used to sign the demo JWTs. In production you would verify tokens
    # from your identity provider with its public keys instead.
    jwt_secret: str = "change-me-in-production-please-32b"

    # Master switch. Off means write tools are hidden from the tool list and refused.
    writes_enabled: bool = True

    # Only these clients (the token's `azp` claim) may use write tools.
    # The chat service is trusted because it can show the approval card.
    # External clients (Claude Code, Cursor, ...) and the mobile app are not on
    # the list, so they get read tools only.
    write_clients: tuple[str, ...] = field(default=("chat-service",))

    # How long an approval stays valid.
    approval_ttl_seconds: int = 300

    # Public URL of this server, used by the chat service.
    public_url: str = "http://127.0.0.1:8000"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.getenv("HOTEL_DB", cls.db_path),
            jwt_secret=os.getenv("JWT_SECRET", cls.jwt_secret),
            writes_enabled=_bool(os.getenv("WRITES_ENABLED"), cls.writes_enabled),
            write_clients=_list(os.getenv("WRITE_CLIENTS"), ("chat-service",)),
            approval_ttl_seconds=int(os.getenv("APPROVAL_TTL_SECONDS", cls.approval_ttl_seconds)),
            public_url=os.getenv("PUBLIC_URL", cls.public_url),
        )
