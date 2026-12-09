"""8-step closed autonomous loop with adversarial verification, budgets, and circuit breaker."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis_bridge.config import CoreLoopConfig
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.kill_switch import KillSwitch
from jarvis_bridge.core.llm import LlmClient, LlmError
from jarvis_bridge.core.memory import MemoryStore
from jarvis_bridge.core.prompts import (
    PLANNER_PROMPT,
    REFLECTOR_PROMPT,
    VERIFIER_PROMPT,
)
from jarvis_bridge.core.tools import ToolRegistry
from jarvis_bridge.resilience import BridgeError


@dataclass(frozen=True)
class GoalRecord:
    """Persisted goal row."""

    id: str
    title: str
    status: str
    priority: int
    due: str | None
    created_at: str
    updated_at: str | None
    meta: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "priority": self.priority,
            "due": self.due,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "meta": self.meta,
        }


class GoalManager:
    """CRUD helper for goals and tasks in SQLite."""

    def __init__(self, db: CoreDatabase) -> None:
        self.db = db

    def create_goal(
        self,
        title: str,
        *,
        priority: int = 3,
        due: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> GoalRecord:
        cleaned = title.strip()
        if not cleaned:
            raise ValueError("Goal title cannot be empty.")
        now = datetime.now(tz=UTC).isoformat()
        goal_id = f"goal-{uuid.uuid4().hex[:10]}"
        clamped_p = max(1, min(int(priority), 5))
        meta_obj = dict(meta or {})
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO goals (id, title, status, priority, due, created_at, updated_at, meta_json) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
                (goal_id, cleaned, clamped_p, due, now, now, json.dumps(meta_obj)),
            )
        return GoalRecord(
            id=goal_id,
            title=cleaned,
            status="active",
            priority=clamped_p,
            due=due,
            created_at=now,
            updated_at=now,
            meta=meta_obj,
        )

    def list_goals(self, *, status: str | None = None, limit: int = 50) -> list[GoalRecord]:
        capped = max(1, min(int(limit), 200))
        with self.db.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM goals WHERE status = ? ORDER BY priority ASC, created_at DESC LIMIT ?",
                    (status, capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM goals ORDER BY priority ASC, created_at DESC LIMIT ?",
                    (capped,),
                ).fetchall()
        out: list[GoalRecord] = []
        for r in rows:
            try:
                meta = json.loads(r["meta_json"])
            except json.JSONDecodeError:
                meta = {}
            out.append(
                GoalRecord(
                    id=str(r["id"]),
                    title=str(r["title"]),
                    status=str(r["status"]),
                    priority=int(r["priority"]),
                    due=r["due"],
                    created_at=str(r["created_at"]),
                    updated_at=r["updated_at"],
                    meta=meta,
                )
            )
        return out

    def get_goal(self, goal_id: str) -> GoalRecord | None:
        with self.db.connect() as conn:
            r = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
        if r is None:
            return None
        try:
            meta = json.loads(r["meta_json"])
        except json.JSONDecodeError:
            meta = {}
        return GoalRecord(
            id=str(r["id"]),
            title=str(r["title"]),
            status=str(r["status"]),
            priority=int(r["priority"]),
            due=r["due"],
            created_at=str(r["created_at"]),
            updated_at=r["updated_at"],
            meta=meta,
        )

    def add_task(self, *, goal_id: str | None, title: str, status: str = "pending") -> str:
        task_id = f"task-{uuid.uuid4().hex[:10]}"
        now = datetime.now(tz=UTC).isoformat()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO tasks (id, goal_id, title, status, attempt, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?)",
                (task_id, goal_id, title.strip(), status, now, now),
            )
        return task_id

    def update_task(self, task_id: str, *, status: str, attempt: int | None = None, last_error: str | None = None) -> None:
        now = datetime.now(tz=UTC).isoformat()
        with self.db.connect() as conn:
            if attempt is not None:
                conn.execute(
                    "UPDATE tasks SET status = ?, attempt = ?, last_error = ?, updated_at = ? WHERE id = ?",
                    (status, attempt, last_error, now, task_id),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET status = ?, last_error = ?, updated_at = ? WHERE id = ?",
                    (status, last_error, now, task_id),
                )


class AgentLoop:
    """Closed-loop planner -> executor -> verifier -> reflector -> decide -> budget."""

    def __init__(
        self,
        *,
        db: CoreDatabase,
        llm: LlmClient,
        tools: ToolRegistry,
        memories: MemoryStore,
        audit: AuditLogger,
        kill_switch: KillSwitch,
        config: CoreLoopConfig | None = None,
        runs_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.llm = llm
        self.tools = tools
        self.memories = memories
        self.audit = audit
        self.kill_switch = kill_switch
        self.config = config or CoreLoopConfig()
        self.goals = GoalManager(db)
        self.runs_dir = runs_dir or (db.db_path.parent / "runs")

    def _observe(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            events = conn.execute(
                "SELECT id, source, type, payload_json, seen_at FROM events "
                "ORDER BY seen_at DESC LIMIT 10"
            ).fetchall()
        return {
            "recent_events": [
                {
                    "id": str(e["id"]),
                    "source": str(e["source"]),
                    "type": str(e["type"]),
                    "seen_at": str(e["seen_at"]),
                }
                for e in events
            ]
        }

    def _retrieve(self, goal_text: str) -> dict[str, Any]:
        recalled = self.memories.recall(goal_text, k=5)
        active_goals = self.goals.list_goals(status="active", limit=5)
        return {
            "memories": [m.to_dict() for m in recalled],
            "active_goals": [g.to_dict() for g in active_goals],
        }

    def plan_goal(
        self,
        goal_text: str,
        *,
        context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], int, int]:
        """Produce a structured JSON plan with up to 12 steps."""
        ctx = context or self._retrieve(goal_text)
        tool_list = self.tools.list_tools()
        user_prompt = json.dumps(
            {
                "goal": goal_text,
                "available_tools": [
                    {"name": t["name"], "risk": t["risk"], "params": t["parameters"]}
                    for t in tool_list
                ],
                "context": ctx,
            },
            ensure_ascii=False,
        )
        plan_obj, resp = self.llm.complete_json(
            system_prompt=PLANNER_PROMPT,
            user_prompt=user_prompt,
            max_tokens=1200,
        )
        steps = list(plan_obj.get("steps") or [])[: min(12, self.config.max_turns)]
        plan_obj["steps"] = steps
        return plan_obj, resp.tokens_in, resp.tokens_out

    def verify_step(
        self,
        step: dict[str, Any],
        observed: dict[str, Any],
    ) -> tuple[dict[str, Any], int, int]:
        """Independently verify that the step's expected outcome happened."""
        prompt = json.dumps({"step": step, "observed_result": observed}, ensure_ascii=False, default=str)
        verdict, resp = self.llm.complete_json(
            system_prompt=VERIFIER_PROMPT,
            user_prompt=prompt,
            max_tokens=400,
        )
        return (
            {
                "ok": bool(verdict.get("ok", False)),
                "evidence": str(verdict.get("evidence", "")),
                "fix_hint": str(verdict.get("fix_hint", "")),
            },
            resp.tokens_in,
            resp.tokens_out,
        )

    def reflect(self, goal_text: str, outcome: str, step_results: list[dict[str, Any]]) -> tuple[str, str, int, int]:
        """Generate one lesson and one next line, storing lesson memory."""
        prompt = json.dumps(
            {"goal": goal_text, "outcome": outcome, "steps": step_results[-6:]},
            ensure_ascii=False,
            default=str,
        )
        resp = self.llm.complete(
            system_prompt=REFLECTOR_PROMPT,
            user_prompt=prompt,
            max_tokens=200,
        )
        lesson = ""
        next_line = "none"
        for ln in resp.text.splitlines():
            low = ln.strip().lower()
            if low.startswith("lesson:"):
                lesson = ln.split(":", 1)[1].strip()
            elif low.startswith("next:"):
                next_line = ln.split(":", 1)[1].strip()
        if not lesson:
            lesson = f"Goal '{goal_text[:60]}' finished with outcome '{outcome}'."
        return lesson, next_line, resp.tokens_in, resp.tokens_out

    def run(
        self,
        goal_text: str,
        *,
        goal_id: str | None = None,
        approval_ids: dict[int, str] | None = None,
        dry_run: bool = False,
        max_turns: int | None = None,
        max_tokens: int | None = None,
        max_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Execute the full 8-step closed loop with budgets, approvals, and kill checks."""
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        started_iso = datetime.now(tz=UTC).isoformat()
        start_mono = time.monotonic()
        cap_turns = max_turns if max_turns is not None else self.config.max_turns
        cap_tokens = max_tokens if max_tokens is not None else self.config.max_tokens
        cap_seconds = max_seconds if max_seconds is not None else self.config.max_seconds

        self.runs_dir.mkdir(parents=True, exist_ok=True)
        run_log_path = self.runs_dir / f"{run_id}.jsonl"

        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO runs (id, goal_id, started, turns, tokens_in, tokens_out, outcome, log_path) "
                "VALUES (?, ?, ?, 0, 0, 0, 'running', ?)",
                (run_id, goal_id, started_iso, str(run_log_path)),
            )

        def trace(stage: str, data: dict[str, Any]) -> None:
            rec = {"ts": datetime.now(tz=UTC).isoformat(), "stage": stage, **data}
            with run_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

        turns = 0
        tokens_in = 0
        tokens_out = 0
        outcome = "completed"
        step_results: list[dict[str, Any]] = []
        pending_approvals: list[dict[str, Any]] = []
        consecutive_failures = 0
        approvals_map = dict(approval_ids or {})

        def check_budget_or_kill() -> str | None:
            if self.kill_switch.wait_or_stop(0.0) or self.kill_switch.is_halted():
                return "killed"
            if turns >= cap_turns:
                return "budget_turns_exceeded"
            if (tokens_in + tokens_out) >= cap_tokens:
                return "budget_tokens_exceeded"
            if (time.monotonic() - start_mono) >= cap_seconds:
                return "budget_time_exceeded"
            return None

        try:
            # 1. OBSERVE & 2. RETRIEVE
            obs = self._observe()
            ctx = self._retrieve(goal_text)
            ctx.update(obs)
            trace("observe_retrieve", {"memory_count": len(ctx["memories"])})

            if halt_reason := check_budget_or_kill():
                outcome = halt_reason
                raise StopIteration(outcome)

            # 3. PLAN
            plan, p_in, p_out = self.plan_goal(goal_text, context=ctx)
            tokens_in += p_in
            tokens_out += p_out
            turns += 1
            steps: list[dict[str, Any]] = list(plan.get("steps") or [])
            trace("plan", {"step_count": len(steps), "done_when": plan.get("done_when")})

            idx = 0
            replanned = False
            while idx < len(steps):
                if halt_reason := check_budget_or_kill():
                    outcome = halt_reason
                    break

                step = dict(steps[idx])
                step_num = int(step.get("n", idx + 1))
                tool_name = str(step.get("tool", ""))
                args = dict(step.get("args") or {})
                task_id = self.goals.add_task(
                    goal_id=goal_id,
                    title=str(step.get("action", tool_name))[:160],
                    status="running",
                )

                # Kill check immediately before every tool call.
                if self.kill_switch.wait_or_stop(0.0) or self.kill_switch.is_halted():
                    self.goals.update_task(task_id, status="killed", last_error="kill_switch")
                    outcome = "killed"
                    break

                # 4. ACT (with at most 1 retry on verification failure)
                step_verified = False
                last_verdict: dict[str, Any] = {}
                last_observed: dict[str, Any] = {}
                for attempt in (1, 2):
                    if halt_reason := check_budget_or_kill():
                        outcome = halt_reason
                        break
                    turns += 1
                    try:
                        observed = self.tools.execute(
                            tool_name,
                            args,
                            approval_id=approvals_map.get(step_num),
                            dry_run=dry_run,
                            actor=f"run:{run_id}",
                        )
                    except BridgeError as exc:
                        observed = exc.to_dict()

                    last_observed = observed
                    # Check if blocked awaiting approval
                    if isinstance(observed, dict) and observed.get("status") in (
                        "preview_only",
                        "blocked_pending_approval",
                    ):
                        pending_approvals.append(observed)
                        self.goals.update_task(task_id, status="awaiting_approval", attempt=attempt)
                        trace("awaiting_approval", {"step": step_num, "tool": tool_name})
                        outcome = "awaiting_approval"
                        break

                    # 5. VERIFY
                    if self.kill_switch.is_halted():
                        outcome = "killed"
                        break
                    verdict, v_in, v_out = self.verify_step(step, observed)
                    tokens_in += v_in
                    tokens_out += v_out
                    if self.kill_switch.is_halted():
                        outcome = "killed"
                        break
                    last_verdict = verdict
                    trace(
                        "act_verify",
                        {"step": step_num, "attempt": attempt, "tool": tool_name, "verdict": verdict},
                    )
                    if verdict["ok"]:
                        step_verified = True
                        consecutive_failures = 0
                        self.goals.update_task(task_id, status="done", attempt=attempt)
                        break

                    # Retry once with fix_hint if available
                    if attempt == 1 and verdict.get("fix_hint"):
                        args["_fix_hint"] = verdict["fix_hint"]
                        self.goals.update_task(
                            task_id,
                            status="retrying",
                            attempt=attempt,
                            last_error=verdict.get("evidence", ""),
                        )

                step_results.append(
                    {
                        "step": step_num,
                        "tool": tool_name,
                        "observed": last_observed,
                        "verdict": last_verdict,
                        "verified": step_verified,
                    }
                )

                if outcome in ("awaiting_approval", "killed", "budget_turns_exceeded", "budget_tokens_exceeded", "budget_time_exceeded"):
                    break

                if not step_verified:
                    consecutive_failures += 1
                    self.goals.update_task(
                        task_id,
                        status="failed",
                        attempt=2,
                        last_error=str(last_verdict.get("evidence", "verification failed")),
                    )
                    if consecutive_failures >= self.config.circuit_breaker_failures:
                        outcome = "circuit_open"
                        trace("circuit_breaker", {"consecutive_failures": consecutive_failures})
                        break
                    if not replanned:
                        replanned = True
                        new_plan, rp_in, rp_out = self.plan_goal(
                            f"{goal_text} (replan after failure on step {step_num}: {last_verdict.get('fix_hint', '')})",
                            context=ctx,
                        )
                        tokens_in += rp_in
                        tokens_out += rp_out
                        steps = list(new_plan.get("steps") or [])
                        idx = 0
                        continue
                    outcome = "escalated"
                    break

                idx += 1

        except StopIteration:
            pass
        except LlmError as exc:
            outcome = "llm_unavailable"
            trace("error", {"error": str(exc)})

        # 6. REFLECT (even on partial/stopped runs if LLM available)
        lesson = ""
        next_action = "none"
        try:
            if not self.kill_switch.is_halted():
                lesson, next_action, r_in, r_out = self.reflect(goal_text, outcome, step_results)
                tokens_in += r_in
                tokens_out += r_out
        except LlmError:
            lesson = f"Goal '{goal_text[:60]}' ended with '{outcome}'."

        if lesson:
            self.memories.add(
                lesson,
                kind="lesson",
                source=f"run:{run_id}",
                importance=0.8,
            )

        # 7. DECIDE
        if outcome == "awaiting_approval":
            decision = "ask"
        elif outcome in ("completed",):
            decision = "speak"
        elif outcome in ("circuit_open", "escalated"):
            decision = "ask"
        else:
            decision = "wait"

        ended_iso = datetime.now(tz=UTC).isoformat()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE runs SET ended = ?, turns = ?, tokens_in = ?, tokens_out = ?, outcome = ? "
                "WHERE id = ?",
                (ended_iso, turns, tokens_in, tokens_out, outcome, run_id),
            )

        self.audit.record(
            actor="agent_loop",
            action="run_finished",
            payload={
                "run_id": run_id,
                "goal": goal_text,
                "turns": turns,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "outcome": outcome,
                "decision": decision,
            },
            result=outcome,
        )
        trace("finish", {"outcome": outcome, "decision": decision, "lesson": lesson})

        return {
            "run_id": run_id,
            "goal_id": goal_id,
            "outcome": outcome,
            "decision": decision,
            "turns": turns,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "lesson": lesson,
            "next": next_action,
            "pending_approvals": pending_approvals,
            "steps": step_results,
            "log_path": str(run_log_path),
        }

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "goal_id": row["goal_id"],
            "started": str(row["started"]),
            "ended": row["ended"],
            "turns": int(row["turns"]),
            "tokens_in": int(row["tokens_in"]),
            "tokens_out": int(row["tokens_out"]),
            "outcome": str(row["outcome"]),
            "log_path": row["log_path"],
        }
