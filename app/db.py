"""SQLite storage for quotes, approvals and the audit log (standard library sqlite3)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id               TEXT PRIMARY KEY,
    rfq_id                 TEXT NOT NULL,
    customer_id            TEXT NOT NULL,
    prepared_by            TEXT,
    created_at             TEXT NOT NULL,
    routing                TEXT NOT NULL,   -- specialist_only | approver_required | duplicate
    status                 TEXT NOT NULL,   -- pending_signoff | pending_approval | approved | rejected | duplicate
    net_total              TEXT,            -- Decimal as text, exact
    effective_discount_pct TEXT,
    approver_id            TEXT,            -- routed approver, backup already applied
    duplicate_of           TEXT,
    flags_json             TEXT NOT NULL DEFAULT '[]',
    seq                    INTEGER NOT NULL -- position in draft_quotes.json
);
CREATE TABLE IF NOT EXISTS approvals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_id   TEXT NOT NULL REFERENCES quotes(draft_id),
    user_id    TEXT NOT NULL,
    step       TEXT NOT NULL,   -- signoff | approval
    decision   TEXT NOT NULL,   -- signed_off | approved | rejected
    comment    TEXT,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_id      TEXT,
    who           TEXT,             -- X-User-Id as sent (may be unknown or empty)
    action        TEXT NOT NULL,    -- seed | signoff | approve | reject
    allowed       INTEGER NOT NULL, -- 1 = performed, 0 = denied
    status_before TEXT,
    status_after  TEXT,
    detail        TEXT,
    "when"        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_quote ON audit_log(quote_id);
"""


def utc_now() -> str:
    # Wall-clock time of the action itself, for the audit trail. Business "today"
    # (pricing, out-of-office, staleness) always comes from PROCESSING_TIME instead.
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path | str, now: Callable[[], str] = utc_now):
        self.path = str(path)
        self.now = now
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # ---- quotes ----
    def quote_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]

    def seed(self, drafts: list[dict], results: list[dict]) -> None:
        by_id = {d["draft_id"]: d for d in drafts}
        with self._conn:
            for seq, r in enumerate(results):
                d = by_id[r["draft_id"]]
                status = "duplicate" if r["status"] == "duplicate" else "pending_signoff"
                self._conn.execute(
                    "INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        r["draft_id"], d["rfq_id"], d["customer_id"], d.get("prepared_by"), d["created_at"],
                        r["status"], status,
                        None if r["net_total"] is None else f"{r['net_total']:.2f}",
                        None if r["effective_discount_pct"] is None else f"{r['effective_discount_pct']:.2f}",
                        r["approver_id"], r["duplicate_of"], json.dumps(r["specialist_review_flags"]), seq,
                    ),
                )
                self._audit(r["draft_id"], "system", "seed", True, None, status,
                            f"routing={r['status']} approver={r['approver_id']}")

    def get_quote(self, quote_id: str) -> Optional[dict[str, Any]]:
        row = self._conn.execute("SELECT * FROM quotes WHERE draft_id = ?", (quote_id,)).fetchone()
        return _quote(row) if row else None

    def list_quotes(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM quotes", ()
        if status:
            sql, args = sql + " WHERE status = ?", (status,)
        return [_quote(r) for r in self._conn.execute(sql + " ORDER BY seq", args)]

    def approvals_for(self, quote_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM approvals WHERE quote_id = ? ORDER BY id", (quote_id,))
        return [dict(r) for r in rows]

    def transition(self, quote_id: str, user_id: str, action: str, step: str, decision: str,
                   status_before: str, status_after: str, comment: Optional[str]) -> None:
        """Change status, record the approval and the audit entry in one transaction."""
        with self._conn:
            cur = self._conn.execute(
                "UPDATE quotes SET status = ? WHERE draft_id = ? AND status = ?",
                (status_after, quote_id, status_before),
            )
            if cur.rowcount != 1:
                raise RuntimeError("quote status changed concurrently")
            self._conn.execute(
                "INSERT INTO approvals (quote_id, user_id, step, decision, comment, decided_at) VALUES (?,?,?,?,?,?)",
                (quote_id, user_id, step, decision, comment, self.now()),
            )
            self._audit(quote_id, user_id, action, True, status_before, status_after, comment)

    # ---- audit ----
    def audit_denied(self, quote_id: Optional[str], who: Optional[str], action: str,
                     status: Optional[str], reason: str) -> None:
        with self._conn:
            self._audit(quote_id, who, action, False, status, status, reason)

    def audit_entries(self, quote_id: Optional[str] = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM audit_log", ()
        if quote_id:
            sql, args = sql + " WHERE quote_id = ?", (quote_id,)
        rows = self._conn.execute(sql + " ORDER BY id", args)
        return [{**dict(r), "allowed": bool(r["allowed"])} for r in rows]

    def _audit(self, quote_id, who, action, allowed, before, after, detail) -> None:
        self._conn.execute(
            'INSERT INTO audit_log (quote_id, who, action, allowed, status_before, status_after, detail, "when") '
            "VALUES (?,?,?,?,?,?,?,?)",
            (quote_id, who, action, int(allowed), before, after, detail, self.now()),
        )


def _quote(row: sqlite3.Row) -> dict[str, Any]:
    q = dict(row)
    q["specialist_review_flags"] = json.loads(q.pop("flags_json"))
    for key in ("net_total", "effective_discount_pct"):
        q[key] = None if q[key] is None else float(q[key])
    q.pop("seq")
    return q
