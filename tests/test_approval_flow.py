"""The safety rules, tested against the dispatcher directly."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta

import pytest

from hotel_mcp import booking_api as api
from hotel_mcp.auth import AuthError, MCP_AUDIENCE, issue_token, web_caller
from hotel_mcp.framework.contracts import Refused, Tool
from hotel_mcp.framework.dispatcher import ApprovalError, Dispatcher
from hotel_mcp.tools import bookings as booking_tools

from .conftest import booking_args, mcp_as, web_as


def preview(dispatcher: Dispatcher, user: str = "alice", **overrides) -> dict:
    return dispatcher.call("create_booking", booking_args(**overrides), mcp_as(dispatcher.settings, user))


# ----------------------------------------------------------------- previews


def test_preview_writes_nothing(dispatcher):
    result = preview(dispatcher)
    assert result["status"] == "confirmation_required"
    assert result["preview"]["side_effects"] == ["Your saved card ending 4242 will be charged €240.00"]
    assert api.count_bookings(dispatcher.db) == 0
    assert api.count_charges(dispatcher.db, "alice") == 0


def test_tool_call_cannot_carry_an_approval(dispatcher):
    with pytest.raises(Refused, match="cannot approve"):
        dispatcher.call(
            "create_booking",
            {**booking_args(), "confirmation_id": "c_123"},
            mcp_as(dispatcher.settings, "alice"),
        )


def test_unknown_fields_are_refused(dispatcher):
    with pytest.raises(Refused, match="Invalid arguments"):
        dispatcher.call("create_booking", {**booking_args(), "price": 1}, mcp_as(dispatcher.settings, "alice"))


@pytest.mark.parametrize("bad, message", [
    ({"guests": 3}, "fits at most 2"),
    ({"hotel": "Nowhere Inn"}, "no hotel called"),
    ({"check_out": booking_args()["check_in"]}, "after check-in"),
    ({"check_in": "2020-01-01", "check_out": "2020-01-03"}, "past"),
])
def test_bad_requests_are_refused_at_preview(dispatcher, bad, message):
    with pytest.raises(Refused, match=message):
        preview(dispatcher, **bad)


# ------------------------------------------------------------------ access


@pytest.mark.parametrize("user, client_id", [
    ("alice", "claude-code"),   # external MCP client
    ("alice", "mobile-app"),    # no approval card on mobile
    ("carol", "chat-service"),  # user without bookings:write
])
def test_write_tools_are_hidden_and_refused(dispatcher, user, client_id):
    caller = mcp_as(dispatcher.settings, user, client_id)
    names = {tool.name for tool in dispatcher.visible_tools(caller)}
    assert names == {"search_rooms", "list_my_bookings"}
    with pytest.raises(Refused):
        dispatcher.call("create_booking", booking_args(), caller)


def test_master_switch_hides_write_tools(dispatcher):
    dispatcher.settings = replace(dispatcher.settings, writes_enabled=False)
    caller = mcp_as(dispatcher.settings, "alice")
    assert "create_booking" not in {t.name for t in dispatcher.visible_tools(caller)}
    with pytest.raises(Refused, match="turned off"):
        dispatcher.call("create_booking", booking_args(), caller)


def test_mcp_token_cannot_be_used_as_web_login(settings):
    token = issue_token(settings, "alice", MCP_AUDIENCE, "chat-service")
    with pytest.raises(AuthError, match="audience"):
        web_caller(settings, f"Bearer {token}")


# ----------------------------------------------------------------- approve


def test_approve_books_and_charges_once(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    result = dispatcher.approve(cid, web_as(dispatcher.settings, "alice"))
    assert result["status"] == "committed"
    assert result["result"]["booking_id"].startswith("BK-")
    assert api.count_bookings(dispatcher.db) == 1
    assert api.count_charges(dispatcher.db, "alice") == 1


def test_concurrent_approvals_commit_once(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    alice = web_as(dispatcher.settings, "alice")

    def approve(_):
        try:
            return dispatcher.approve(cid, alice)["result"]["booking_id"]
        except ApprovalError as exc:  # "being saved right now" is fine too
            return exc.status

    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(approve, range(8)))

    booking_ids = {o for o in outcomes if isinstance(o, str)}
    assert len(booking_ids) == 1
    assert api.count_bookings(dispatcher.db) == 1
    assert api.count_charges(dispatcher.db, "alice") == 1


def test_retry_returns_the_first_result(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    alice = web_as(dispatcher.settings, "alice")
    first = dispatcher.approve(cid, alice)
    second = dispatcher.approve(cid, alice)
    assert first == second
    assert api.count_bookings(dispatcher.db) == 1


def test_only_the_same_user_can_approve(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    with pytest.raises(ApprovalError) as err:
        dispatcher.approve(cid, web_as(dispatcher.settings, "bob"))
    assert err.value.status == 403
    assert api.count_bookings(dispatcher.db) == 0


def test_price_change_refuses_the_commit(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    api.set_price(dispatcher.db, "Seaview Hotel", "double", 13000)
    with pytest.raises(ApprovalError) as err:
        dispatcher.approve(cid, web_as(dispatcher.settings, "alice"))
    assert err.value.status == 409
    assert api.count_bookings(dispatcher.db) == 0


def test_sold_out_refuses_the_commit(dispatcher):
    cid = preview(dispatcher, room_type="suite", guests=2)["confirmation_id"]
    # Someone else books the only suite first.
    other = preview(dispatcher, user="bob", room_type="suite", guests=2)["confirmation_id"]
    dispatcher.approve(other, web_as(dispatcher.settings, "bob"))
    with pytest.raises(ApprovalError, match="No suite room is free") as err:
        dispatcher.approve(cid, web_as(dispatcher.settings, "alice"))
    assert err.value.status == 409


def test_expired_approval_is_refused(dispatcher):
    dispatcher.settings = replace(dispatcher.settings, approval_ttl_seconds=0)
    cid = preview(dispatcher)["confirmation_id"]
    with pytest.raises(ApprovalError) as err:
        dispatcher.approve(cid, web_as(dispatcher.settings, "alice"))
    assert err.value.status == 410


def test_cancelled_approval_cannot_be_approved(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    alice = web_as(dispatcher.settings, "alice")
    assert dispatcher.cancel(cid, alice)["status"] == "cancelled"
    with pytest.raises(ApprovalError) as err:
        dispatcher.approve(cid, alice)
    assert err.value.status == 409


def test_committed_approval_cannot_be_cancelled(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    alice = web_as(dispatcher.settings, "alice")
    dispatcher.approve(cid, alice)
    with pytest.raises(ApprovalError, match="Too late"):
        dispatcher.cancel(cid, alice)


def test_unexpected_error_is_reported_as_unknown_and_never_rerun(dispatcher, monkeypatch):
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("payment provider timed out")

    monkeypatch.setattr(api, "create_booking", broken)
    cid = preview(dispatcher)["confirmation_id"]
    alice = web_as(dispatcher.settings, "alice")
    for _ in range(2):
        with pytest.raises(ApprovalError, match="unknown") as err:
            dispatcher.approve(cid, alice)
        assert err.value.status == 500
    assert calls == [1]  # the retry did not run the handler again


# ------------------------------------------------------------ cancel_booking


def test_cancel_booking_after_free_cancellation_keeps_one_night(dispatcher):
    soon_in = date.today() + timedelta(days=1)
    soon_out = soon_in + timedelta(days=2)
    alice = web_as(dispatcher.settings, "alice")
    cid = preview(dispatcher, check_in=soon_in.isoformat(), check_out=soon_out.isoformat())["confirmation_id"]
    booking_id = dispatcher.approve(cid, alice)["result"]["booking_id"]

    result = dispatcher.call("cancel_booking", {"booking_id": booking_id}, mcp_as(dispatcher.settings, "alice"))
    changes = {c["field"]: c["after"] for c in result["preview"]["changes"]}
    assert changes["Refund"] == "€120.00"
    assert "has passed" in result["preview"]["warnings"][0]

    done = dispatcher.approve(result["confirmation_id"], alice)
    assert done["result"]["status"] == "cancelled"


def test_cannot_cancel_someone_elses_booking(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    booking_id = dispatcher.approve(cid, web_as(dispatcher.settings, "alice"))["result"]["booking_id"]
    with pytest.raises(Refused, match="not found"):
        dispatcher.call("cancel_booking", {"booking_id": booking_id}, mcp_as(dispatcher.settings, "bob"))


# ------------------------------------------------------------------ audit


def test_audit_log_tags_ai_changes_with_the_human_actor(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    dispatcher.approve(cid, web_as(dispatcher.settings, "alice"))
    entries = dispatcher.audit.entries(f"mcp-ai:{cid}")
    assert [(e["action"], e["actor"]) for e in entries] == [("preview", "alice"), ("commit", "alice")]
    assert entries[1]["object"].startswith("Booking#BK-")


# ------------------------------------------------------- tool declarations


def _tool(**overrides) -> Tool:
    fields = dict(
        name="t",
        description="",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda args, ctx: {},
    )
    fields.update(overrides)
    return Tool(**fields)


def test_tools_must_reject_unknown_fields():
    with pytest.raises(ValueError, match="additionalProperties"):
        _tool(input_schema={"type": "object", "properties": {}})


def test_tools_must_never_accept_a_confirmation_id():
    schema = {"type": "object", "properties": {"confirmation_id": {"type": "string"}}, "additionalProperties": False}
    with pytest.raises(ValueError, match="confirmation_id"):
        _tool(input_schema=schema)


def test_write_tools_must_require_approval():
    with pytest.raises(ValueError, match="must require approval"):
        _tool(mutation=True, required_scope="bookings:write", requires_confirmation=False)


def test_every_write_tool_in_the_registry_needs_approval():
    writes = [t.name for t in booking_tools.TOOLS if t.mutation]
    assert writes == ["create_booking", "cancel_booking"]
    assert all(t.needs_approval for t in booking_tools.TOOLS if t.mutation)


# ------------------------------------------------------------ race windows


def _swap_preview(dispatcher, tool_name, during_recheck):
    """Run `during_recheck` while approve() is re-running the preview: the gap
    between approve's status check and its claim."""
    from dataclasses import replace as dc_replace

    tool = dispatcher.tools[tool_name]

    def preview_then_interfere(args, ctx):
        result = tool.preview(args, ctx)
        during_recheck()
        return result

    dispatcher.tools[tool_name] = dc_replace(tool, preview=preview_then_interfere)


def test_cancel_during_approve_wins_and_nothing_is_written(dispatcher):
    cid = preview(dispatcher)["confirmation_id"]
    alice = web_as(dispatcher.settings, "alice")
    cancelled = []
    _swap_preview(dispatcher, "create_booking", lambda: cancelled.append(dispatcher.cancel(cid, alice)))

    with pytest.raises(ApprovalError, match="cancelled") as err:
        dispatcher.approve(cid, alice)

    assert cancelled[0]["status"] == "cancelled"
    assert err.value.status == 409
    assert api.count_bookings(dispatcher.db) == 0
    assert api.count_charges(dispatcher.db, "alice") == 0


def test_expiry_during_approve_wins_and_nothing_is_written(dispatcher):
    import sqlite3

    cid = preview(dispatcher)["confirmation_id"]

    def expire():
        with sqlite3.connect(dispatcher.settings.db_path) as conn:
            conn.execute("UPDATE approvals SET expires_at = 0 WHERE id = ?", (cid,))

    _swap_preview(dispatcher, "create_booking", expire)
    with pytest.raises(ApprovalError) as err:
        dispatcher.approve(cid, web_as(dispatcher.settings, "alice"))
    assert err.value.status == 410
    assert api.count_bookings(dispatcher.db) == 0
