"""Audit log.

Every AI-proposed write is tagged with `mcp-ai:<approval id>` in the
correlation id (`cid`). The actor is always the human who approved it, so
"what did the AI change?" is one filter, and "who decided?" is still clear.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from ..db import Database

logger = logging.getLogger("hotel_mcp.audit")

AI_TAG = "mcp-ai"


def ai_cid(approval_id: str) -> str:
    return f"{AI_TAG}:{approval_id}"


class AuditLog:
    def __init__(self, db: Database):
        self.db = db

    def record(
        self,
        *,
        actor: str,
        action: str,
        obj: str,
        cid: str,
        detail: Optional[dict[str, Any]] = None,
    ) -> None:
        detail_json = json.dumps(detail, default=str) if detail else None
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO audit_log (actor, action, object, cid, detail) VALUES (?, ?, ?, ?, ?)",
                (actor, action, obj, cid, detail_json),
            )
        logger.info("audit actor=%s action=%s object=%s cid=%s", actor, action, obj, cid)

    def entries(self, cid_prefix: Optional[str] = None) -> list[dict]:
        with self.db.read() as conn:
            if cid_prefix:
                rows = conn.execute(
                    "SELECT * FROM audit_log WHERE cid LIKE ? ORDER BY id", (cid_prefix + "%",)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
        return [dict(row) for row in rows]
