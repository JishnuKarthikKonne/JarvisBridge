"""Append-only redacted audit trail backed by JSONL + SQLite."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.logging import redact_string, redact_value


@dataclass(frozen=True)
class AuditEntry:
    """Single immutable audit record."""

    ts: str
    actor: str
    action: str
    payload: dict[str, Any]
    result: str
    row_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.row_id,
            "ts": self.ts,
            "actor": self.actor,
            "action": self.action,
            "payload": self.payload,
            "result": self.result,
        }


class AuditLogger:
    """Thread-safe append-only audit logger with automatic secret redaction."""

    def __init__(self, *, log_path: Path, db: CoreDatabase | None = None) -> None:
        self.log_path = Path(log_path)
        self.db = db
        self._lock = threading.Lock()

    def record(
        self,
        *,
        actor: str,
        action: str,
        payload: dict[str, Any] | None = None,
        result: str = "ok",
    ) -> AuditEntry:
        """Redact payload/result, write to SQLite audit table, and append to JSONL."""
        ts = datetime.now(tz=UTC).isoformat()
        safe_actor = redact_string(actor.strip() or "unknown")
        safe_action = redact_string(action.strip() or "unknown")
        safe_payload = redact_value(payload if payload is not None else {})
        if not isinstance(safe_payload, dict):
            safe_payload = {"value": safe_payload}
        safe_result = redact_string(str(result))
        payload_json = json.dumps(safe_payload, ensure_ascii=False, default=str)

        with self._lock:
            row_id: int | None = None
            if self.db is not None:
                with self.db.connect() as conn:
                    cur = conn.execute(
                        "INSERT INTO audit (ts, actor, action, payload_json, result) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (ts, safe_actor, safe_action, payload_json, safe_result),
                    )
                    row_id = int(cur.lastrowid) if cur.lastrowid is not None else None

            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            line_obj = {
                "id": row_id,
                "ts": ts,
                "actor": safe_actor,
                "action": safe_action,
                "payload": safe_payload,
                "result": safe_result,
            }
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(line_obj, ensure_ascii=False, default=str) + "\n")
                fh.flush()

        return AuditEntry(
            ts=ts,
            actor=safe_actor,
            action=safe_action,
            payload=safe_payload,
            result=safe_result,
            row_id=row_id,
        )

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return the most recent audit records from SQLite (or JSONL fallback)."""
        capped = max(1, min(limit, 200))
        if self.db is not None:
            with self.db.connect() as conn:
                rows = conn.execute(
                    "SELECT id, ts, actor, action, payload_json, result "
                    "FROM audit ORDER BY id DESC LIMIT ?",
                    (capped,),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    parsed_payload = json.loads(row["payload_json"])
                except json.JSONDecodeError:
                    parsed_payload = {"raw": row["payload_json"]}
                out.append(
                    {
                        "id": int(row["id"]),
                        "ts": row["ts"],
                        "actor": row["actor"],
                        "action": row["action"],
                        "payload": parsed_payload,
                        "result": row["result"],
                    }
                )
            return out

        if not self.log_path.is_file():
            return []
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        entries: list[dict[str, Any]] = []
        for raw in reversed(lines[-capped:]):
            try:
                entries.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return entries
