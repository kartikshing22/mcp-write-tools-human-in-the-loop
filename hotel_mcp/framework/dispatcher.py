"""The one place every tool call and every approval goes through.

`call()` is what the MCP endpoint uses. For a write tool it only builds a
preview and stores a pending approval. Nothing is written.

`approve()` is what the approve route uses, with the user's web login. It is
the only path that runs a write handler.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import jsonschema

from ..auth import WRITE_SCOPE, Caller
from ..config import Settings
from ..db import Database
from .approvals import ApprovalStore, CommitStore
from .audit import AuditLog, ai_cid
from .contracts import Refused, Tool, ToolContext

logger = logging.getLogger("hotel_mcp.dispatcher")


class ApprovalError(Exception):
    """An approve or cancel request that can't go ahead. Has an HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Dispatcher:
    def __init__(self, settings: Settings, db: Database, tools: list[Tool]):
        self.settings = settings
        self.db = db
        self.tools = {tool.name: tool for tool in tools}
        self.approvals = ApprovalStore(db)
        self.commits = CommitStore(db)
        self.audit = AuditLog(db)

    # ------------------------------------------------------------------ access

    def _denied_reason(self, tool: Tool, caller: Caller) -> str | None:
        if tool.mutation and not self.settings.writes_enabled:
            return "Write tools are turned off"
        if not caller.has_scope(tool.required_scope):
            return "This client can't use write tools. Use the app to make changes."
        if tool.required_permission and tool.required_permission not in caller.permissions:
            return "You don't have permission for this"
        return None

    def visible_tools(self, caller: Caller) -> list[Tool]:
        """Only the tools this caller may use. A client without write scope
        (Claude Code, Cursor, the mobile app) never even sees write tools."""
        return [tool for tool in self.tools.values() if self._denied_reason(tool, caller) is None]

    # ------------------------------------------------------------------- calls

    def call(self, name: str, args: dict[str, Any], caller: Caller) -> dict:
        tool = self.tools.get(name)
        if tool is None:
            raise Refused(f"Unknown tool: {name}")

        # A tool call can never carry an approval. Approval happens in the app.
        if "confirmation_id" in args:
            raise Refused("Tools cannot approve anything. The user approves in the app.")

        try:
            jsonschema.validate(args, tool.input_schema)
        except jsonschema.ValidationError as exc:
            raise Refused(f"Invalid arguments: {exc.message}") from exc

        reason = self._denied_reason(tool, caller)
        if reason:
            raise Refused(reason)

        ctx = ToolContext(caller=caller, db=self.db)

        if tool.needs_approval:
            preview = tool.preview(args, ctx)  # must not write anything
            approval = self.approvals.create(
                tool=tool.name,
                args=args,
                user_id=caller.user_id,
                preview=preview,
                ttl_seconds=self.settings.approval_ttl_seconds,
            )
            self.audit.record(
                actor=caller.user_id,
                action="preview",
                obj=tool.name,
                cid=ai_cid(approval.id),
                detail={"client": caller.client_id, "args": args},
            )
            return {
                "status": "confirmation_required",
                "confirmation_id": approval.id,
                "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(approval.expires_at)),
                "preview": preview.to_dict(),
                "message": (
                    "Nothing has been changed yet. The user must approve this in the app. "
                    "Describe the preview to the user and wait."
                ),
            }

        return tool.handler(args, ctx)

    # --------------------------------------------------------------- approvals

    def approve(self, approval_id: str, caller: Caller) -> dict:
        """Run an approved write. `caller` must come from a web-app token."""
        approval = self.approvals.get(approval_id)
        if approval is None:
            raise ApprovalError(404, "Approval not found")
        if approval.user_id != caller.user_id:
            raise ApprovalError(403, "Only the person who saw the preview can approve it")

        # A retry or a double-click: return the first result, never run again.
        saved = self.commits.get(approval_id)
        if saved is not None:
            return self._saved_result(saved)

        if approval.status == "cancelled":
            raise ApprovalError(409, "This change was cancelled")
        if approval.expired():
            raise ApprovalError(410, "This approval has expired. Ask for a new preview.")

        tool = self.tools.get(approval.tool)
        if tool is None:
            raise ApprovalError(409, "This tool no longer exists")
        if tool.required_permission and tool.required_permission not in caller.permissions:
            raise ApprovalError(403, "You don't have permission for this")
        if not self.settings.writes_enabled:
            raise ApprovalError(409, "Write tools are turned off")

        # Check again: does the world still match what the user approved?
        ctx = ToolContext(caller=caller, db=self.db)
        try:
            fresh = tool.preview(approval.args, ctx)
        except Refused as exc:
            raise ApprovalError(409, f"{exc} Ask for a new preview.") from exc
        if fresh.fingerprint() != approval.fingerprint:
            raise ApprovalError(409, "Something changed since the preview. Ask for a new one.")

        # Claim the approval. Only one request can ever get past this line, and
        # only while the approval is still pending: a Cancel or the expiry that
        # landed during the checks above wins.
        if not self.commits.claim(approval_id):
            saved = self.commits.get(approval_id)
            if saved is not None:
                return self._saved_result(saved)
            current = self.approvals.get(approval_id)
            if current.status == "cancelled":
                raise ApprovalError(409, "This change was cancelled")
            if current.expired():
                raise ApprovalError(410, "This approval has expired. Ask for a new preview.")
            raise ApprovalError(409, f"This change can't be approved: it is {current.status}")

        cid = ai_cid(approval_id)
        commit_ctx = ToolContext(
            caller=caller, db=self.db, idempotency_key=approval_id, approved=approval.preview
        )
        try:
            result = tool.handler(approval.args, commit_ctx)
        except Refused as exc:
            # The handler refused before writing (its transaction rolled back).
            response = {"status": "failed", "confirmation_id": approval_id, "error": str(exc)}
            self.commits.save(approval_id, "failed", response)
            self.approvals.set_status(approval_id, "failed")
            self.audit.record(actor=caller.user_id, action="commit_failed", obj=tool.name, cid=cid,
                              detail={"error": str(exc)})
            raise ApprovalError(409, f"{exc}. Nothing was changed. Ask for a new preview.") from exc
        except Exception as exc:
            # We don't know if the write happened. Say so; never say "nothing changed".
            logger.exception("commit %s failed with an unexpected error", approval_id)
            response = {
                "status": "unknown",
                "confirmation_id": approval_id,
                "error": "The result is unknown. Check your bookings before trying again.",
            }
            self.commits.save(approval_id, "unknown", response)
            self.approvals.set_status(approval_id, "unknown")
            self.audit.record(actor=caller.user_id, action="commit_unknown", obj=tool.name, cid=cid,
                              detail={"error": repr(exc)})
            raise ApprovalError(500, response["error"]) from exc

        response = {"status": "committed", "confirmation_id": approval_id, "result": result}
        self.commits.save(approval_id, "committed", response)
        self.approvals.set_status(approval_id, "committed")
        self.audit.record(
            actor=caller.user_id,
            action="commit",
            obj=result.get("object", tool.name),
            cid=cid,
            detail=result,
        )
        return response

    def cancel(self, approval_id: str, caller: Caller) -> dict:
        approval = self.approvals.get(approval_id)
        if approval is None:
            raise ApprovalError(404, "Approval not found")
        if approval.user_id != caller.user_id:
            raise ApprovalError(403, "Only the person who saw the preview can cancel it")
        if not self.approvals.cancel_if_pending(approval_id):
            current = self.approvals.get(approval_id)
            raise ApprovalError(409, f"Too late to cancel: this change is {current.status}")
        self.audit.record(actor=caller.user_id, action="cancel", obj=approval.tool, cid=ai_cid(approval_id))
        return {"status": "cancelled", "confirmation_id": approval_id}

    def _saved_result(self, saved: dict | None) -> dict:
        if saved is None or saved["response"] is None:
            raise ApprovalError(409, "This change is being saved right now. Check again in a moment.")
        response = saved["response"]
        if response["status"] == "committed":
            return response
        if response["status"] == "failed":
            raise ApprovalError(409, f"{response['error']}. Nothing was changed.")
        raise ApprovalError(500, response["error"])
