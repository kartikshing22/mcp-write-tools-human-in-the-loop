"""Tokens and callers.

There are two kinds of token, told apart by their audience (`aud`):

* `mcp` tokens are what the model's MCP client sends to the MCP endpoint.
* `web` tokens are the user's own web-app login. Only these can approve.

The model never has a `web` token, so it can never call the approve route.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import jwt

from .config import Settings

MCP_AUDIENCE = "mcp"
WEB_AUDIENCE = "web"

READ_SCOPE = "bookings:read"
WRITE_SCOPE = "bookings:write"

# Demo users and what each one may do on the platform. In a real system this
# comes from your user database, and the MCP server asks the platform.
USERS: dict[str, dict] = {
    "alice": {"name": "Alice", "permissions": {"bookings:read", "bookings:write"}},
    "bob": {"name": "Bob", "permissions": {"bookings:read", "bookings:write"}},
    "carol": {"name": "Carol", "permissions": {"bookings:read"}},
}


class AuthError(Exception):
    """The token is missing, invalid, expired or for the wrong audience."""


@dataclass(frozen=True)
class Caller:
    user_id: str
    client_id: str
    scopes: frozenset[str] = field(default_factory=frozenset)
    permissions: frozenset[str] = field(default_factory=frozenset)

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


def issue_token(
    settings: Settings,
    user_id: str,
    audience: str,
    client_id: str,
    ttl_seconds: int = 3600,
) -> str:
    """Create a demo token. A real system gets these from its identity provider."""
    now = int(time.time())
    claims = {
        "sub": user_id,
        "aud": audience,
        "azp": client_id,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def _decode(settings: Settings, token: str, audience: str) -> dict:
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], audience=audience)
    except jwt.InvalidAudienceError as exc:
        raise AuthError(f"This token is not valid here (expected audience '{audience}')") from exc
    except jwt.PyJWTError as exc:
        raise AuthError(f"Invalid token: {exc}") from exc


def bearer_token(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthError("Missing bearer token")
    return authorization.split(" ", 1)[1].strip()


def mcp_caller(settings: Settings, authorization: str | None) -> Caller:
    """Who is calling the MCP endpoint, and which scopes they get.

    Write scope is granted only when writes are switched on AND the token was
    issued to a trusted client. A web token, or a token from Claude Code,
    Cursor or the mobile app, never gets it.
    """
    claims = _decode(settings, bearer_token(authorization), MCP_AUDIENCE)
    user = USERS.get(claims["sub"])
    if user is None:
        raise AuthError("Unknown user")

    scopes = {READ_SCOPE}
    if settings.writes_enabled and claims.get("azp") in settings.write_clients:
        scopes.add(WRITE_SCOPE)

    return Caller(
        user_id=claims["sub"],
        client_id=claims.get("azp", ""),
        scopes=frozenset(scopes),
        permissions=frozenset(user["permissions"]),
    )


def web_caller(settings: Settings, authorization: str | None) -> Caller:
    """The user's own web-app login. Required by the approve and cancel routes."""
    claims = _decode(settings, bearer_token(authorization), WEB_AUDIENCE)
    user = USERS.get(claims["sub"])
    if user is None:
        raise AuthError("Unknown user")
    return Caller(
        user_id=claims["sub"],
        client_id=claims.get("azp", ""),
        permissions=frozenset(user["permissions"]),
    )
