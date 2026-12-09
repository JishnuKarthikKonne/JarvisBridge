"""MCP tool registrations for the 12 Jarvis Core tools."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import MCPServer

from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.brief import BriefWriter
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.kill_switch import KillSwitch
from jarvis_bridge.core.llm import LlmError
from jarvis_bridge.core.loop import AgentLoop, GoalManager
from jarvis_bridge.core.memory import MemoryKind, MemoryStore
from jarvis_bridge.core.suggestions import SuggestionEngine
from jarvis_bridge.core.tools import ToolRegistry
from jarvis_bridge.logging import log_event
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate, ApprovalRequiredError

CORE_MCP_TOOL_NAMES: tuple[str, ...] = (
    "core.remember",
    "core.recall",
    "core.set_goal",
    "core.list_goals",
    "core.plan",
    "core.execute_step",
    "core.verify",
    "core.suggest",
    "core.get_brief",
    "core.approve",
    "core.status",
    "core.kill",
)


@dataclass
class CoreMcpContext:
    """Runtime dependencies required by core.* MCP tools."""

    db: CoreDatabase
    audit: AuditLogger
    kill_switch: KillSwitch
    memories: MemoryStore
    brief_writer: BriefWriter
    goals: GoalManager
    tools: ToolRegistry
    loop: AgentLoop
    suggestions: SuggestionEngine
    approval_gate: ApprovalGate


def _guarded_core_call(
    *,
    ctx: CoreMcpContext,
    logger: logging.Logger,
    tool_name: str,
    payload: dict[str, Any],
    fn: Callable[[], dict[str, Any]],
    allow_when_halted: bool = False,
) -> dict[str, Any]:
    if not allow_when_halted and ctx.kill_switch.is_halted():
        ctx.audit.record(
            actor="mcp",
            action=tool_name,
            payload=payload,
            result="blocked_kill_switch",
        )
        return BridgeError(
            BridgeErrorCode.PHASE_CAP_BLOCKED,
            f"Tool '{tool_name}' blocked because global kill switch is halted.",
        ).to_dict()

    try:
        out = fn()
        ctx.audit.record(
            actor="mcp",
            action=tool_name,
            payload=payload,
            result="ok",
        )
        return out
    except BridgeError as exc:
        log_event(logger, logging.WARNING, f"mcp_{tool_name}_error", error_code=exc.code.value)
        ctx.audit.record(actor="mcp", action=tool_name, payload=payload, result=exc.code.value)
        return exc.to_dict()
    except ApprovalRequiredError as exc:
        ctx.audit.record(actor="mcp", action=tool_name, payload=payload, result="approval_required")
        return BridgeError(BridgeErrorCode.APPROVAL_REQUIRED, str(exc)).to_dict()
    except LlmError as exc:
        ctx.audit.record(actor="mcp", action=tool_name, payload=payload, result="llm_error")
        return BridgeError(
            BridgeErrorCode.RATE_LIMITED if exc.rate_limited else BridgeErrorCode.TRANSPORT_UNAVAILABLE,
            str(exc),
            retryable=exc.rate_limited,
        ).to_dict()
    except (ValueError, TypeError) as exc:
        ctx.audit.record(actor="mcp", action=tool_name, payload=payload, result="invalid_input")
        return BridgeError(BridgeErrorCode.INVALID_INPUT, str(exc)).to_dict()


def register_core_mcp_tools(
    mcp: MCPServer,
    *,
    ctx: CoreMcpContext,
    logger: logging.Logger,
) -> None:
    """Register all 12 core.* MCP tools onto an MCPServer instance."""

    @mcp.tool(
        name="core.remember",
        description="Store a persistent memory (fact, episodic, lesson, or preference).",
    )
    def core_remember(
        text: str,
        kind: MemoryKind = "fact",
        source: str = "mcp",
        importance: float = 0.6,
    ) -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.remember",
            payload={"kind": kind, "source": source, "importance": importance},
            fn=lambda: ctx.memories.add(
                text, kind=kind, source=source, importance=importance
            ).to_dict(),
        )

    @mcp.tool(
        name="core.recall",
        description="Retrieve top-k memories matching a query via cosine + importance + recency.",
    )
    def core_recall(
        query: str,
        k: int = 5,
        kind: MemoryKind | None = None,
    ) -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.recall",
            payload={"query": query, "k": k, "kind": kind},
            fn=lambda: {
                "matches": [
                    m.to_dict() for m in ctx.memories.recall(query, k=k, kind=kind)
                ]
            },
        )

    @mcp.tool(
        name="core.set_goal",
        description="Create and track a new goal in SQLite.",
    )
    def core_set_goal(
        title: str,
        priority: int = 3,
        due: str | None = None,
    ) -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.set_goal",
            payload={"title": title, "priority": priority, "due": due},
            fn=lambda: ctx.goals.create_goal(title, priority=priority, due=due).to_dict(),
        )

    @mcp.tool(
        name="core.list_goals",
        description="List tracked goals ordered by priority and recency.",
    )
    def core_list_goals(
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.list_goals",
            payload={"status": status, "limit": limit},
            fn=lambda: {
                "goals": [g.to_dict() for g in ctx.goals.list_goals(status=status, limit=limit)]
            },
        )

    @mcp.tool(
        name="core.plan",
        description="Generate a structured JSON action plan (max 12 steps) for a goal.",
    )
    def core_plan(goal: str) -> dict[str, Any]:
        def _do_plan() -> dict[str, Any]:
            plan_obj, tok_in, tok_out = ctx.loop.plan_goal(goal)
            return {"plan": plan_obj, "tokens_in": tok_in, "tokens_out": tok_out}

        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.plan",
            payload={"goal": goal},
            fn=_do_plan,
        )

    @mcp.tool(
        name="core.execute_step",
        description="Execute one tool step through ToolRegistry with risk tier and approval enforcement.",
    )
    def core_execute_step(
        tool: str,
        args: dict[str, Any] | None = None,
        approval_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.execute_step",
            payload={"tool": tool, "dry_run": dry_run, "has_approval": approval_id is not None},
            fn=lambda: ctx.tools.execute(
                tool, args or {}, approval_id=approval_id, dry_run=dry_run, actor="mcp"
            ),
        )

    @mcp.tool(
        name="core.verify",
        description="Adversarially verify whether an executed step achieved its expected result.",
    )
    def core_verify(
        step: dict[str, Any],
        observed: dict[str, Any],
    ) -> dict[str, Any]:
        def _do_verify() -> dict[str, Any]:
            verdict, tok_in, tok_out = ctx.loop.verify_step(step, observed)
            return {**verdict, "tokens_in": tok_in, "tokens_out": tok_out}

        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.verify",
            payload={"step": step},
            fn=_do_verify,
        )

    @mcp.tool(
        name="core.suggest",
        description="Score a candidate event and queue a proactive nudge if warranted.",
    )
    def core_suggest(
        source: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        build_running: bool = False,
    ) -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.suggest",
            payload={"source": source, "event_type": event_type, "build_running": build_running},
            fn=lambda: ctx.suggestions.evaluate_event(
                source=source,
                event_type=event_type,
                payload=payload,
                build_running=build_running,
            ).to_dict(),
        )

    @mcp.tool(
        name="core.get_brief",
        description="Generate and return the grounded 5-bullet morning brief.",
    )
    def core_get_brief(format: str = "json") -> dict[str, Any]:
        def _do_brief() -> dict[str, Any]:
            brief = ctx.brief_writer.generate()
            if format.strip().lower() in ("markdown", "md", "text"):
                return {
                    "date": brief["date"],
                    "path": brief["path"],
                    "markdown": brief["markdown"],
                }
            return brief

        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.get_brief",
            payload={"format": format},
            fn=_do_brief,
        )

    @mcp.tool(
        name="core.approve",
        description="Approve a pending MUTATE_LOW or HIGH_RISK action ticket by approval_id + expected_hash.",
    )
    def core_approve(
        approval_id: str,
        expected_hash: str,
        approver: str = "jishn",
    ) -> dict[str, Any]:
        def _do_approve() -> dict[str, Any]:
            ticket = ctx.approval_gate.approve(
                approval_id,
                expected_hash=expected_hash,
                approver=approver,
            )
            pub = ticket.to_public_dict()
            with ctx.db.connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO approvals (id, action, payload_json, status, decided_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        ticket.approval_id,
                        f"{ticket.adapter}.{ticket.action}",
                        json.dumps(pub, ensure_ascii=False, default=str),
                        ticket.status.value,
                        pub.get("decided_at"),
                    ),
                )
            return pub

        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.approve",
            payload={"approval_id": approval_id, "approver": approver},
            fn=_do_approve,
        )

    @mcp.tool(
        name="core.status",
        description="Return Jarvis Core health, kill switch state, table counts, and pending approvals.",
    )
    def core_status() -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.status",
            payload={},
            allow_when_halted=True,
            fn=lambda: {
                "service": "jarvis-core",
                "halted": ctx.kill_switch.is_halted(),
                "kill_switch": ctx.kill_switch.status().to_dict(),
                "table_counts": ctx.db.table_counts(),
                "pending_approvals": ctx.approval_gate.pending_count(),
                "approvals_pending": ctx.approval_gate.pending_count(),
                **ctx.db.status_metrics(),
                "provider_health": dict(ctx.loop.llm.provider_health),
            },
        )

    @mcp.tool(
        name="core.kill",
        description="Immediately trip the global kill switch and halt all autonomous actions.",
    )
    def core_kill(
        reason: str = "MCP core.kill",
        actor: str = "mcp",
    ) -> dict[str, Any]:
        return _guarded_core_call(
            ctx=ctx,
            logger=logger,
            tool_name="core.kill",
            payload={"reason": reason, "actor": actor},
            allow_when_halted=True,
            fn=lambda: {
                "ok": True,
                **ctx.kill_switch.trigger(reason=reason, actor=actor).to_dict(),
            },
        )
