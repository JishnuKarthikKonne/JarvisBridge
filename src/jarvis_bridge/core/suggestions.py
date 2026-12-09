"""Proactive suggestion scorer with rate-limiting, deduplication, and quiet hours."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from jarvis_bridge.config import CoreSuggestionsConfig
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.llm import LlmClient, LlmError
from jarvis_bridge.core.prompts import SUGGESTION_SCORER_PROMPT

_QUIET_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_WS_RE = re.compile(r"\s+")


def is_quiet_time(now: datetime, quiet_hours: str) -> bool:
    """Return True if now (HH:MM) falls inside quiet_hours (e.g. '22:00-07:00')."""
    cleaned = quiet_hours.strip().lower()
    if not cleaned or cleaned in ("off", "none"):
        return False
    m = _QUIET_RE.match(cleaned)
    if not m:
        return False
    sh, sm, eh, em = (int(m.group(i)) for i in range(1, 5))
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    cur_m = now.hour * 60 + now.minute
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def compute_nudge_hash(kind: str, text: str) -> str:
    """Deterministic dedupe hash over nudge kind + normalized text."""
    norm = _WS_RE.sub(" ", text.strip()).lower()
    return hashlib.sha256(f"{kind.strip().lower()}::{norm}".encode()).hexdigest()


@dataclass(frozen=True)
class NudgeDecision:
    """Outcome of scoring an event for proactive interruption."""

    interrupt: bool
    score: float
    reason: str
    message: str
    nudge_id: str | None = None
    suppressed: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "interrupt": self.interrupt,
            "score": round(self.score, 3),
            "reason": self.reason,
            "message": self.message,
            "nudge_id": self.nudge_id,
            "suppressed": self.suppressed,
        }


class SuggestionEngine:
    """Scores events and manages the persistent nudge queue."""

    def __init__(
        self,
        *,
        db: CoreDatabase,
        llm: LlmClient,
        audit: AuditLogger,
        config: CoreSuggestionsConfig | None = None,
    ) -> None:
        self.db = db
        self.llm = llm
        self.audit = audit
        self.config = config or CoreSuggestionsConfig()

    def _heuristic_score(self, source: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Deterministic fallback scorer when no LLM provider is reachable."""
        et = event_type.lower()
        if "vip" in et or "urgent" in et or payload.get("vip") or payload.get("urgent"):
            sender = str(payload.get("from", "VIP contact"))
            subject = str(payload.get("subject", "Urgent message"))
            return {
                "interrupt": True,
                "score": 0.88,
                "reason": f"Urgent/VIP email from {sender}",
                "message": f"Sir, urgent email from {sender}: '{subject}'. Should I draft a reply?",
            }
        if "calendar" in et or source == "calendar":
            title = str(payload.get("title", "Upcoming meeting"))
            mins = payload.get("minutes_until", 30)
            return {
                "interrupt": True,
                "score": 0.85,
                "reason": f"Calendar event within {mins} minutes",
                "message": f"Sir, '{title}' starts in {mins} minutes.",
            }
        if "idle" in et:
            goal = str(payload.get("next_goal", "your top active goal"))
            return {
                "interrupt": True,
                "score": 0.78,
                "reason": "Idle over 2h during work hours",
                "message": f"Sir, ready to continue with {goal}?",
            }
        if "morning_brief" in et:
            return {
                "interrupt": True,
                "score": 0.82,
                "reason": "First activity morning brief",
                "message": str(payload.get("summary", "Sir, your morning brief is ready.")),
            }
        return {
            "interrupt": False,
            "score": 0.35,
            "reason": "Low-urgency informational event",
            "message": str(payload.get("summary", "")),
        }

    def _score_with_llm_or_fallback(
        self,
        source: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        prompt = json.dumps(
            {"source": source, "event_type": event_type, "payload": payload},
            ensure_ascii=False,
            default=str,
        )
        try:
            scored, _resp = self.llm.complete_json(
                system_prompt=SUGGESTION_SCORER_PROMPT,
                user_prompt=prompt,
                max_tokens=300,
                max_time_s=5.0,
            )
            return {
                "interrupt": bool(scored.get("interrupt", False)),
                "score": float(scored.get("score", 0.0)),
                "reason": str(scored.get("reason", "")),
                "message": str(scored.get("message", "")),
            }
        except (LlmError, ValueError, TypeError):
            return self._heuristic_score(source, event_type, payload)

    def _within_rate_limit(self, now: datetime) -> bool:
        if self.config.min_gap_min <= 0:
            return False
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT created_at FROM nudges WHERE status IN ('pending', 'spoken') "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return False
        try:
            last_dt = datetime.fromisoformat(str(row["created_at"]))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=UTC)
            gap_min = (now - last_dt).total_seconds() / 60.0
            return gap_min < float(self.config.min_gap_min)
        except ValueError:
            return False

    def _is_duplicate(self, dedupe_hash: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id FROM nudges WHERE dedupe_hash = ? LIMIT 1",
                (dedupe_hash,),
            ).fetchone()
        return row is not None

    def evaluate_event(
        self,
        *,
        source: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        build_running: bool = False,
        now: datetime | None = None,
    ) -> NudgeDecision:
        """Record event, score candidate nudge, enforce guardrails, and queue if warranted."""
        now_dt = now or datetime.now(tz=UTC)
        now_iso = now_dt.isoformat()
        clean_payload = dict(payload or {})
        event_id = f"evt-{uuid.uuid4().hex[:12]}"

        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO events (id, source, type, payload_json, seen_at) VALUES (?, ?, ?, ?, ?)",
                (event_id, source, event_type, json.dumps(clean_payload, default=str), now_iso),
            )

        scored = self._score_with_llm_or_fallback(source, event_type, clean_payload)
        score = max(0.0, min(1.0, float(scored.get("score", 0.0))))
        message = str(scored.get("message", "")).strip()
        reason = str(scored.get("reason", "")).strip()
        wants_interrupt = bool(scored.get("interrupt", False)) and score >= self.config.threshold and bool(message)

        if not wants_interrupt:
            return NudgeDecision(
                interrupt=False,
                score=score,
                reason=reason or "Below interruption threshold",
                message=message,
                suppressed="below_threshold",
            )

        if build_running:
            return NudgeDecision(
                interrupt=False,
                score=score,
                reason=reason,
                message=message,
                suppressed="long_build_active",
            )

        if is_quiet_time(now_dt, self.config.quiet_hours):
            return NudgeDecision(
                interrupt=False,
                score=score,
                reason=reason,
                message=message,
                suppressed="quiet_hours",
            )

        dedupe_hash = compute_nudge_hash(event_type, message)
        if self._is_duplicate(dedupe_hash):
            return NudgeDecision(
                interrupt=False,
                score=score,
                reason=reason,
                message=message,
                suppressed="duplicate",
            )

        if self._within_rate_limit(now_dt):
            return NudgeDecision(
                interrupt=False,
                score=score,
                reason=reason,
                message=message,
                suppressed="rate_limited",
            )

        nudge_id = f"ndg-{uuid.uuid4().hex[:10]}"
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO nudges (id, kind, text, score, status, dedupe_hash, created_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                (nudge_id, event_type, message, score, dedupe_hash, now_iso),
            )

        self.audit.record(
            actor="suggestions",
            action="nudge_queued",
            payload={"nudge_id": nudge_id, "source": source, "event_type": event_type, "score": score},
            result="pending",
        )
        return NudgeDecision(
            interrupt=True,
            score=score,
            reason=reason,
            message=message,
            nudge_id=nudge_id,
        )

    def mark_spoken(self, nudge_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE nudges SET status = 'spoken' WHERE id = ?", (nudge_id,))

    def list_nudges(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 200))
        with self.db.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT id, kind, text, score, status, created_at FROM nudges "
                    "WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, kind, text, score, status, created_at FROM nudges "
                    "ORDER BY created_at DESC LIMIT ?",
                    (capped,),
                ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "kind": str(r["kind"]),
                "text": str(r["text"]),
                "score": float(r["score"]),
                "status": str(r["status"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def dismiss_nudge(self, nudge_id: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE nudges SET status = 'dismissed' WHERE id = ?",
                (nudge_id,),
            )
            ok = cur.rowcount > 0
        if ok:
            self.audit.record(
                actor="user",
                action="nudge_dismissed",
                payload={"nudge_id": nudge_id},
                result="dismissed",
            )
        return ok
