from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hotel_mcp.auth import MCP_AUDIENCE, WEB_AUDIENCE, issue_token, mcp_caller, web_caller  # noqa: E402
from hotel_mcp.config import Settings  # noqa: E402
from hotel_mcp.db import Database  # noqa: E402
from hotel_mcp.framework.dispatcher import Dispatcher  # noqa: E402
from hotel_mcp.tools.bookings import TOOLS  # noqa: E402

CHECK_IN = date.today() + timedelta(days=90)
CHECK_OUT = CHECK_IN + timedelta(days=2)


def booking_args(**overrides) -> dict:
    args = {
        "hotel": "Seaview Hotel",
        "room_type": "double",
        "check_in": CHECK_IN.isoformat(),
        "check_out": CHECK_OUT.isoformat(),
        "guests": 2,
    }
    args.update(overrides)
    return args


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(db_path=str(tmp_path / "test.db"))


@pytest.fixture
def dispatcher(settings) -> Dispatcher:
    db = Database(settings.db_path)
    db.init()
    return Dispatcher(settings, db, TOOLS)


def mcp_as(settings: Settings, user: str, client_id: str = "chat-service"):
    token = issue_token(settings, user, MCP_AUDIENCE, client_id)
    return mcp_caller(settings, f"Bearer {token}")


def web_as(settings: Settings, user: str):
    token = issue_token(settings, user, WEB_AUDIENCE, "web-app")
    return web_caller(settings, f"Bearer {token}")
