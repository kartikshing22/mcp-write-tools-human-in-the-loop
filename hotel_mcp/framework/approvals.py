"""Pending approvals and the commit-once record.

Two stores, both kept on the server and never in the model's context:

* approvals: what the user was shown, who may approve it, and when it expires.
* commits: one row per approval that started committing. The row's PRIMARY
  KEY is the lock that makes "one approval commits at most once" true.

With Redis you would use `SET commit:<id> in_progress NX EX 86400` for the
claim. The idea is the same: only the first caller wins.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

from ..db import Database
from .contracts import Preview


@dataclass(frozen=True)
class Approval:
    id: str
    tool: str
    args: dict
    user_id: str
    preview: Preview
    fingerprint: str
    status: str
    created_at: float
    expires_at: float

    def expired(self, now: Optional[float] = None) -> bool:
        return (now or time.time()) >= self.expires_at


class ApprovalStore:
    def __init__(self, db: Database):
        self.db = db

    def create(self, *, tool: str, args: dict, user_id: str, preview: Preview, ttl_seconds: int) -> Approval:
        now = time.time()
        approval = Approval(
            id="c_" + secrets.token_hex(6),
            tool=tool,
            args=args,
            user_id=user_id,
            preview=preview,
            fingerprint=preview.fingerprint(),
            status="pending",
            created_at=now,
            expires_at=now + ttl_seconds,
        )
        preview_data = {**preview.to_dict(), "commit_checks": preview.commit_checks}
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO approvals (id, tool, args_json, user_id, preview_json, fingerprint,"
                " status, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    approval.id,
                    tool,
                    json.dumps(args),
                    user_id,
                    json.dumps(preview_data),
                    approval.fingerprint,
                    approval.status,
                    approval.created_at,
                    approval.expires_at,
                ),
            )
        return approval

    def get(self, approval_id: str) -> Optional[Approval]:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if row is None:
            return None
        return Approval(
            id=row["id"],
            tool=row["tool"],
            args=json.loads(row["args_json"]),
            user_id=row["user_id"],
            preview=Preview.from_dict(json.loads(row["preview_json"])),
            fingerprint=row["fingerprint"],
            status=row["status"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        )

    def set_status(self, approval_id: str, status: str) -> None:
        with self.db.tx() as conn:
            conn.execute("UPDATE approvals SET status = ? WHERE id = ?", (status, approval_id))

    def cancel_if_pending(self, approval_id: str) -> bool:
        """Cancel only if nothing has started committing. Returns True if cancelled."""
        with self.db.tx() as conn:
            cur = conn.execute(
                "UPDATE approvals SET status = 'cancelled' WHERE id = ? AND status = 'pending'"
                " AND NOT EXISTS (SELECT 1 FROM commits WHERE approval_id = ?)",
                (approval_id, approval_id),
            )
            return cur.rowcount == 1


class CommitStore:
    def __init__(self, db: Database):
        self.db = db

    def claim(self, approval_id: str, now: Optional[float] = None) -> bool:
        """True only for the first caller, and only while the approval is
        still pending and not expired. Everyone else gets False.

        Two things make this safe:
        * approval_id is the PRIMARY KEY, so two requests can't both insert.
        * The insert happens only if the approval is still pending, checked in
          the same statement. Checking first and inserting later leaves a gap:
          a Cancel (or the expiry) landing in between would be ignored, and
          the booking would still be made.
        """
        now = now or time.time()
        try:
            with self.db.tx() as conn:
                cur = conn.execute(
                    "INSERT INTO commits (approval_id, status)"
                    " SELECT ?, 'in_progress' WHERE EXISTS ("
                    "   SELECT 1 FROM approvals WHERE id = ? AND status = 'pending' AND expires_at > ?)",
                    (approval_id, approval_id, now),
                )
                return cur.rowcount == 1
        except sqlite3.IntegrityError:
            return False

    def save(self, approval_id: str, status: str, response: dict) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE commits SET status = ?, response_json = ?, updated_at = datetime('now')"
                " WHERE approval_id = ?",
                (status, json.dumps(response), approval_id),
            )

    def get(self, approval_id: str) -> Optional[dict]:
        """The saved record: {"status": ..., "response": {...} or None}."""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT status, response_json FROM commits WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "status": row["status"],
            "response": json.loads(row["response_json"]) if row["response_json"] else None,
        }
