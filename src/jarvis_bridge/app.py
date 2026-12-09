"""FastAPI loopback application exposing /healthz, /readyz, /approvals, and /mcp."""

from __future__ import annotations

import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from jarvis_bridge import __version__
from jarvis_bridge.adapters.base import BridgeAdapter
from jarvis_bridge.adapters.files import FilesAdapter
from jarvis_bridge.adapters.gmail import GmailAdapter, build_gmail_adapter
from jarvis_bridge.adapters.outlook import OutlookAdapter, build_outlook_adapter
from jarvis_bridge.adapters.screen import ScreenAdapter
from jarvis_bridge.adapters.whatsapp import WhatsAppAdapter, build_whatsapp_adapter
from jarvis_bridge.config import BridgeConfig
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.brief import BriefWriter, SecondBrainReader
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.embeddings import EmbeddingClient
from jarvis_bridge.core.kill_switch import KillSwitch
from jarvis_bridge.core.llm import LlmClient
from jarvis_bridge.core.loop import AgentLoop
from jarvis_bridge.core.mcp_tools import CoreMcpContext
from jarvis_bridge.core.memory import MemoryKind, MemoryStore
from jarvis_bridge.core.scheduler import CoreScheduler
from jarvis_bridge.core.suggestions import SuggestionEngine
from jarvis_bridge.core.tools import ToolRegistry
from jarvis_bridge.core.voice import VoiceEngine
from jarvis_bridge.credentials import CredentialStore, create_credential_store
from jarvis_bridge.health import HealthMonitor
from jarvis_bridge.logging import configure_logging, log_event
from jarvis_bridge.mcp_server import create_mcp_server
from jarvis_bridge.security.approval import ApprovalGate, ApprovalRequiredError, ApprovalStatus


class ApproveActionRequest(BaseModel):
    """Explicit approval payload bound to a ticket's SHA-256 payload hash."""

    expected_hash: str = Field(min_length=64, max_length=64)
    approver: str = Field(default="jishn", min_length=1, max_length=64)


class RejectActionRequest(BaseModel):
    """Explicit rejection payload."""

    reason: str = Field(default="Rejected by user", max_length=256)
    actor: str = Field(default="jishn", min_length=1, max_length=64)


class KillRequest(BaseModel):
    """Global kill switch trigger payload."""

    reason: str = Field(default="POST /kill", max_length=256)
    actor: str = Field(default="user", min_length=1, max_length=64)


class RememberRequest(BaseModel):
    """Request to store a memory item."""

    text: str = Field(min_length=1, max_length=4000)
    kind: MemoryKind = "fact"
    source: str = Field(default="core", min_length=1, max_length=128)
    importance: float = Field(default=0.5, ge=0.0, le=1.0)


class RecallRequest(BaseModel):
    """Request to retrieve ranked memories."""

    query: str = Field(min_length=1, max_length=1000)
    k: int = Field(default=5, ge=1, le=50)
    kind: MemoryKind | None = None


class CreateGoalRequest(BaseModel):
    """Request to create a tracked goal."""

    title: str = Field(min_length=1, max_length=500)
    priority: int = Field(default=3, ge=1, le=5)
    due: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class RunLoopRequest(BaseModel):
    """Request to execute the autonomous agent loop."""

    goal: str = Field(min_length=1, max_length=1000)
    goal_id: str | None = None
    approval_ids: dict[int, str] = Field(default_factory=dict)
    dry_run: bool = False
    max_turns: int | None = Field(default=None, ge=1, le=50)
    max_tokens: int | None = Field(default=None, ge=100, le=200_000)
    max_seconds: float | None = Field(default=None, gt=0.1, le=1800.0)


class CoreApproveRequest(BaseModel):
    """Approval request bound to ticket approval_id and SHA-256 payload_hash."""

    approval_id: str = Field(min_length=1, max_length=128)
    expected_hash: str = Field(min_length=64, max_length=64)
    approver: str = Field(default="jishn", min_length=1, max_length=64)


class SpeakRequest(BaseModel):
    """Request to speak text via local TTS."""

    text: str = Field(min_length=1, max_length=2000)


class EventIngestRequest(BaseModel):
    """Simulated or live event ingested into SuggestionEngine."""

    source: str = Field(min_length=1, max_length=64)
    event_type: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)
    build_running: bool = False
    speak: bool = True


def build_runtime_components(
    cfg: BridgeConfig,
    *,
    credential_store: CredentialStore | None = None,
    approval_gate: ApprovalGate | None = None,
    gmail_adapter: GmailAdapter | None = None,
    outlook_adapter: OutlookAdapter | None = None,
    whatsapp_adapter: WhatsAppAdapter | None = None,
    files_adapter: FilesAdapter | None = None,
    screen_adapter: ScreenAdapter | None = None,
) -> dict[str, object]:
    """Assemble credential store, approval gate, and all configured adapters."""
    store = credential_store or create_credential_store(cfg.credentials)
    gate = approval_gate or ApprovalGate(
        ttl_seconds=cfg.approval.ttl_seconds,
        max_pending=cfg.approval.max_pending,
    )
    gmail = gmail_adapter or build_gmail_adapter(
        config=cfg.gmail,
        credential_store=store,
        approval_gate=gate,
        namespace=cfg.credentials.namespace,
        resilience_config=cfg.resilience,
    )
    outlook = outlook_adapter or build_outlook_adapter(
        config=cfg.outlook,
        credential_store=store,
        approval_gate=gate,
        namespace=cfg.credentials.namespace,
        resilience_config=cfg.resilience,
    )
    whatsapp = whatsapp_adapter or build_whatsapp_adapter(
        config=cfg.whatsapp,
        credential_store=store,
        approval_gate=gate,
        namespace=cfg.credentials.namespace,
        resilience_config=cfg.resilience,
    )
    files = files_adapter or FilesAdapter(config=cfg, approval_gate=gate)
    screen = screen_adapter or ScreenAdapter(config=cfg, approval_gate=gate)

    adapters: list[BridgeAdapter] = []
    if cfg.gmail.enabled:
        adapters.append(gmail)
    if cfg.outlook.enabled:
        adapters.append(outlook)
    if cfg.whatsapp.enabled:
        adapters.append(whatsapp)
    if cfg.files.enabled:
        adapters.append(files)
    if cfg.screen.enabled:
        adapters.append(screen)

    return {
        "store": store,
        "gate": gate,
        "gmail": gmail,
        "outlook": outlook,
        "whatsapp": whatsapp,
        "files": files,
        "screen": screen,
        "adapters": adapters,
    }


def create_app(
    config: BridgeConfig | None = None,
    *,
    credential_store: CredentialStore | None = None,
    health_monitor: HealthMonitor | None = None,
    approval_gate: ApprovalGate | None = None,
    gmail_adapter: GmailAdapter | None = None,
    outlook_adapter: OutlookAdapter | None = None,
    whatsapp_adapter: WhatsAppAdapter | None = None,
    files_adapter: FilesAdapter | None = None,
    screen_adapter: ScreenAdapter | None = None,
    core_db: CoreDatabase | None = None,
    audit_logger: AuditLogger | None = None,
    kill_switch: KillSwitch | None = None,
    embedding_client: EmbeddingClient | None = None,
    memory_store: MemoryStore | None = None,
    brief_writer: BriefWriter | None = None,
    llm_client: LlmClient | None = None,
    voice_engine: VoiceEngine | None = None,
    enable_scheduler: bool = True,
) -> FastAPI:
    """Create the JarvisBridge local loopback HTTP + MCP service."""
    cfg = config or BridgeConfig()
    comps = build_runtime_components(
        cfg,
        credential_store=credential_store,
        approval_gate=approval_gate,
        gmail_adapter=gmail_adapter,
        outlook_adapter=outlook_adapter,
        whatsapp_adapter=whatsapp_adapter,
        files_adapter=files_adapter,
        screen_adapter=screen_adapter,
    )
    store: CredentialStore = comps["store"]  # type: ignore[assignment]
    gate: ApprovalGate = comps["gate"]  # type: ignore[assignment]
    gmail: GmailAdapter = comps["gmail"]  # type: ignore[assignment]
    outlook: OutlookAdapter = comps["outlook"]  # type: ignore[assignment]
    whatsapp: WhatsAppAdapter = comps["whatsapp"]  # type: ignore[assignment]
    files: FilesAdapter = comps["files"]  # type: ignore[assignment]
    screen: ScreenAdapter = comps["screen"]  # type: ignore[assignment]
    adapters: list[BridgeAdapter] = comps["adapters"]  # type: ignore[assignment]

    monitor = health_monitor or HealthMonitor(
        config=cfg,
        credential_store=store,
        adapters=adapters,
    )
    logger = configure_logging(cfg.logging, bridge_root=cfg.bridge_root)
    started_monotonic = time.monotonic()

    schema_file = cfg.bridge_root / "SCHEMA.sql"
    db = core_db or CoreDatabase(
        cfg.core.db_path,
        schema_path=schema_file if schema_file.is_file() else None,
    )
    db.initialize()

    audit = audit_logger or AuditLogger(log_path=cfg.core.audit_log_path, db=db)
    stop_paths = [cfg.core.stop_file, *cfg.core.extra_stop_files]
    stopper = kill_switch or KillSwitch(
        stop_files=stop_paths,
        poll_interval_s=cfg.core.kill_poll_interval_s,
    )
    stopper.register_callback(
        lambda: audit.record(
            actor="kill_switch",
            action="kill_switch_tripped",
            payload={"stop_files": [str(p) for p in stop_paths]},
            result="halted",
        )
    )

    embedder = embedding_client or EmbeddingClient(
        ollama_base=cfg.core.llm.ollama_base,
        model=cfg.core.llm.embed_model,
        timeout_s=min(0.5, cfg.core.llm.timeout_s),
    )
    memories = memory_store or MemoryStore(db=db, embedder=embedder)
    brain_reader = SecondBrainReader(cfg.core.second_brain_root)
    brief = brief_writer or BriefWriter(
        db=db,
        memory_store=memories,
        second_brain=brain_reader,
        brief_dir=cfg.core.brief_dir,
        mirror_to_second_brain=cfg.core.mirror_brief_to_second_brain,
        gmail_adapter=gmail if cfg.gmail.enabled else None,
        outlook_adapter=outlook if cfg.outlook.enabled else None,
    )
    llm = llm_client or LlmClient(
        config=cfg.core.llm,
        credential_store=store,
        audit_logger=audit,
    )
    tools = ToolRegistry(
        approval_gate=gate,
        audit_logger=audit,
        kill_switch=stopper,
        db=db,
        memory_store=memories,
        files_adapter=files if cfg.files.enabled else None,
        gmail_adapter=gmail if cfg.gmail.enabled else None,
        outlook_adapter=outlook if cfg.outlook.enabled else None,
        whatsapp_adapter=whatsapp if cfg.whatsapp.enabled else None,
        screen_adapter=screen if cfg.screen.enabled else None,
    )
    loop = AgentLoop(
        db=db,
        llm=llm,
        tools=tools,
        memories=memories,
        audit=audit,
        kill_switch=stopper,
        config=cfg.core.loop,
    )
    goal_mgr = loop.goals
    suggestions = SuggestionEngine(
        db=db,
        llm=llm,
        audit=audit,
        config=cfg.core.suggestions,
    )
    voice = voice_engine or VoiceEngine(config=cfg.core.voice, audit=audit)
    scheduler = CoreScheduler(
        scheduler_db_path=cfg.core.scheduler_db_path,
        suggestions=suggestions,
        voice=voice,
        brief_writer=brief,
        goals=goal_mgr,
        kill_switch=stopper,
        audit=audit,
        gmail_adapter=gmail if cfg.gmail.enabled else None,
        enable_background_scheduler=enable_scheduler,
    )
    core_mcp_ctx = CoreMcpContext(
        db=db,
        audit=audit,
        kill_switch=stopper,
        memories=memories,
        brief_writer=brief,
        goals=goal_mgr,
        tools=tools,
        loop=loop,
        suggestions=suggestions,
        approval_gate=gate,
    )

    mcp_server = create_mcp_server(
        health_monitor=monitor,
        gmail_adapter=gmail,
        approval_gate=gate,
        logger=logger,
        outlook_adapter=outlook if cfg.outlook.enabled else None,
        whatsapp_adapter=whatsapp if cfg.whatsapp.enabled else None,
        files_adapter=files if cfg.files.enabled else None,
        screen_adapter=screen if cfg.screen.enabled else None,
        core_context=core_mcp_ctx,
    )
    mcp_http_app = mcp_server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        host=cfg.service.host,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stopper.start_watching()
        scheduler.start()
        if cfg.core.auto_import_jarvis_memory:
            imported = memories.import_jarvis_memory_json(cfg.core.jarvis_data_dir)
            if imported["imported"] > 0:
                audit.record(
                    actor="core",
                    action="jarvis_memory_imported",
                    payload=imported,
                    result="ok",
                )
        audit.record(
            actor="core",
            action="service_started",
            payload={"host": cfg.service.host, "port": cfg.service.port},
            result="ok",
        )
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            scheduler.stop()
            stopper.stop_watching()
            audit.record(
                actor="core",
                action="service_stopped",
                payload={"halted": stopper.is_halted()},
                result="ok",
            )

    app = FastAPI(
        title="JarvisBridge",
        version=__version__,
        description="Local loopback bridge service with MCP gateway, approval gate, and Jarvis Core.",
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.credential_store = store
    app.state.approval_gate = gate
    app.state.gmail_adapter = gmail
    app.state.outlook_adapter = outlook
    app.state.whatsapp_adapter = whatsapp
    app.state.files_adapter = files
    app.state.screen_adapter = screen
    app.state.health_monitor = monitor
    app.state.logger = logger
    app.state.mcp_server = mcp_server
    app.state.core_db = db
    app.state.audit_logger = audit
    app.state.kill_switch = stopper
    app.state.embedding_client = embedder
    app.state.memory_store = memories
    app.state.second_brain_reader = brain_reader
    app.state.brief_writer = brief
    app.state.llm_client = llm
    app.state.tool_registry = tools
    app.state.agent_loop = loop
    app.state.goal_manager = goal_mgr
    app.state.suggestion_engine = suggestions
    app.state.voice_engine = voice
    app.state.scheduler = scheduler

    @app.get("/health")
    def core_health() -> dict[str, object]:
        db_ok = db.ping()
        return {
            "status": "ok" if db_ok else "degraded",
            "service": "jarvis-core",
            "version": __version__,
            "host": cfg.service.host,
            "port": cfg.service.port,
            "db_ok": db_ok,
            "halted": stopper.is_halted(),
        }

    @app.get("/status")
    def core_status() -> dict[str, object]:
        kill_state = stopper.status().to_dict()
        metrics = db.status_metrics()
        provider_health = {
            **llm.provider_health,
            "embeddings": embedder.last_backend,
            "ollama_embeddings_online": embedder.ollama_online,
        }
        return {
            "service": "jarvis-core",
            "version": __version__,
            "uptime_s": round(time.monotonic() - started_monotonic, 3),
            "host": cfg.service.host,
            "port": cfg.service.port,
            "halted": kill_state["halted"],
            "kill_switch": kill_state,
            "db_path": str(cfg.core.db_path),
            "tables": db.table_names(),
            "table_counts": db.table_counts(),
            "pending_approvals": gate.pending_count(),
            "approvals_pending": gate.pending_count(),
            "runs_started": metrics["runs_started"],
            "runs_finished": metrics["runs_finished"],
            "runs_failed": metrics["runs_failed"],
            "nudges": metrics["nudges"],
            "last_error": metrics["last_error"],
            "provider_health": provider_health,
            "recent_audit": audit.recent(limit=10),
        }

    @app.post("/kill")
    def core_kill(body: KillRequest | None = None) -> dict[str, object]:
        req = body or KillRequest()
        status_obj = stopper.trigger(reason=req.reason, actor=req.actor)
        audit.record(
            actor=req.actor,
            action="post_kill",
            payload={"reason": req.reason},
            result="halted",
        )
        log_event(logger, logging.WARNING, "core_kill_triggered", actor=req.actor, reason=req.reason)
        return {"ok": True, **status_obj.to_dict()}

    @app.post("/kill/reset")
    def core_kill_reset(actor: str = "user") -> dict[str, object]:
        try:
            status_obj = stopper.reset(actor=actor)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        audit.record(actor=actor, action="post_kill_reset", payload={}, result="active")
        return {"ok": True, **status_obj.to_dict()}

    @app.get("/brief", response_model=None)
    def get_brief(format: str = "json") -> dict[str, object] | PlainTextResponse:
        result = brief.generate()
        audit.record(
            actor="core",
            action="brief_generated",
            payload={"date": result["date"], "path": result["path"]},
            result="ok",
        )
        if format.strip().lower() in ("markdown", "md", "text"):
            return PlainTextResponse(content=str(result["markdown"]), media_type="text/markdown")
        return result

    @app.get("/core/memory")
    def list_memories(kind: MemoryKind | None = None, limit: int = 50) -> dict[str, object]:
        items = [m.to_dict() for m in memories.list(kind=kind, limit=limit)]
        return {"count": len(items), "memories": items}

    @app.post("/core/remember")
    def remember_item(body: RememberRequest) -> dict[str, object]:
        rec = memories.add(
            body.text,
            kind=body.kind,
            source=body.source,
            importance=body.importance,
        )
        audit.record(
            actor="user",
            action="memory_remember",
            payload={"id": rec.id, "kind": rec.kind, "deduped": rec.deduped},
            result="ok",
        )
        return rec.to_dict()

    @app.post("/core/recall")
    def recall_items(body: RecallRequest) -> dict[str, object]:
        matches = [m.to_dict() for m in memories.recall(body.query, k=body.k, kind=body.kind)]
        return {"count": len(matches), "matches": matches}

    @app.post("/core/goal")
    def create_goal(body: CreateGoalRequest) -> dict[str, object]:
        rec = goal_mgr.create_goal(
            body.title,
            priority=body.priority,
            due=body.due,
            meta=body.meta,
        )
        audit.record(
            actor="user",
            action="goal_created",
            payload=rec.to_dict(),
            result="ok",
        )
        return rec.to_dict()

    @app.get("/core/goals")
    def list_goals(status: str | None = None, limit: int = 50) -> dict[str, object]:
        items = [g.to_dict() for g in goal_mgr.list_goals(status=status, limit=limit)]
        return {"count": len(items), "goals": items}

    @app.post("/core/run")
    def run_loop(body: RunLoopRequest) -> dict[str, object]:
        return loop.run(
            body.goal,
            goal_id=body.goal_id,
            approval_ids=body.approval_ids,
            dry_run=body.dry_run,
            max_turns=body.max_turns,
            max_tokens=body.max_tokens,
            max_seconds=body.max_seconds,
        )

    @app.get("/core/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, object]:
        rec = loop.get_run(run_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
        return rec

    @app.post("/core/approve")
    def core_approve(body: CoreApproveRequest) -> dict[str, object]:
        try:
            ticket = gate.approve(
                body.approval_id,
                expected_hash=body.expected_hash,
                approver=body.approver,
            )
        except ApprovalRequiredError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        pub = ticket.to_public_dict()
        with db.connect() as conn:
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
        audit.record(
            actor=body.approver,
            action="core_approve",
            payload={"approval_id": ticket.approval_id, "tool_action": ticket.action},
            result="approved",
        )
        return pub

    @app.get("/core/approvals")
    def core_list_approvals(status: ApprovalStatus | None = None) -> dict[str, object]:
        tickets = [t.to_public_dict() for t in gate.list_tickets(status=status)]
        return {"count": len(tickets), "approvals": tickets}

    @app.get("/core/nudges")
    def list_nudges(status: str | None = None, limit: int = 50) -> dict[str, object]:
        items = suggestions.list_nudges(status=status, limit=limit)
        return {"count": len(items), "nudges": items}

    @app.post("/core/nudges/{nudge_id}/dismiss")
    def dismiss_nudge(nudge_id: str) -> dict[str, object]:
        ok = suggestions.dismiss_nudge(nudge_id)
        if not ok:
            raise HTTPException(status_code=404, detail=f"Nudge '{nudge_id}' not found.")
        return {"ok": True, "nudge_id": nudge_id, "status": "dismissed"}

    @app.post("/core/speak")
    def speak_text(body: SpeakRequest) -> dict[str, object]:
        return voice.speak(body.text)

    @app.post("/core/events")
    def ingest_event(body: EventIngestRequest) -> dict[str, object]:
        return scheduler.process_event(
            source=body.source,
            event_type=body.event_type,
            payload=body.payload,
            build_running=body.build_running,
            speak=body.speak,
        )

    @app.get("/healthz")
    def healthz() -> dict[str, object]:
        payload = monitor.liveness()
        log_event(logger, logging.DEBUG, "healthz_checked", status=payload["status"])
        return payload

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        is_ready, payload = monitor.readiness()
        status_code = 200 if is_ready else 503
        log_event(
            logger,
            logging.INFO if is_ready else logging.WARNING,
            "readyz_checked",
            ready=is_ready,
        )
        return JSONResponse(content=payload, status_code=status_code)

    @app.get("/approvals")
    def list_approvals(status: ApprovalStatus | None = None) -> dict[str, object]:
        tickets = [t.to_public_dict() for t in gate.list_tickets(status=status)]
        return {"count": len(tickets), "approvals": tickets}

    @app.post("/approvals/{approval_id}/approve")
    def approve_action(approval_id: str, body: ApproveActionRequest) -> dict[str, object]:
        try:
            ticket = gate.approve(
                approval_id,
                expected_hash=body.expected_hash,
                approver=body.approver,
            )
            log_event(
                logger,
                logging.INFO,
                "approval_granted",
                approval_id=approval_id,
                adapter=ticket.adapter,
                action=ticket.action,
            )
            return ticket.to_public_dict()
        except ApprovalRequiredError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/approvals/{approval_id}/reject")
    def reject_action(approval_id: str, body: RejectActionRequest) -> dict[str, object]:
        try:
            ticket = gate.reject(
                approval_id,
                reason=body.reason,
                actor=body.actor,
            )
            log_event(
                logger,
                logging.INFO,
                "approval_rejected",
                approval_id=approval_id,
                adapter=ticket.adapter,
                action=ticket.action,
            )
            return ticket.to_public_dict()
        except ApprovalRequiredError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    app.mount("/mcp", mcp_http_app)
    return app
