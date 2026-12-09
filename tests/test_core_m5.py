"""P5 hardening tests: 429 storm, high-risk approvals, redaction, circuit breaker, restart/resume."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    CoreConfig,
    CoreLlmConfig,
    CoreLoopConfig,
    FilesConfig,
    GmailConfig,
    OutlookConfig,
    ScreenConfig,
    WhatsAppConfig,
)
from jarvis_bridge.core.llm import LlmClient, LlmError
from jarvis_bridge.credentials import InMemoryCredentialStore
from jarvis_bridge.security.approval import ApprovalRequiredError


def _close_app_loggers(app) -> None:
    for handler in list(app.state.logger.handlers):
        app.state.logger.removeHandler(handler)
        handler.close()


def _make_cfg(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=True, transport="mock"),
        outlook=OutlookConfig(enabled=True, transport="mock"),
        whatsapp=WhatsAppConfig(enabled=True, transport="mock"),
        files=FilesConfig(enabled=True),
        screen=ScreenConfig(enabled=False),
        core=CoreConfig(
            extra_stop_files=[],
            auto_import_jarvis_memory=False,
            llm=CoreLlmConfig(ollama_base="http://127.0.0.1:59999", timeout_s=0.5, max_retries=2),
            loop=CoreLoopConfig(max_turns=10, max_tokens=5000, max_seconds=30.0, circuit_breaker_failures=2),
        ),
    )


def test_429_storm_degrades_gracefully_with_bounded_retries(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_cfg(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-openrouter-secret-1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyTestFakeGeminiKey1234567890123")

    calls: list[str] = []
    sleeps: list[float] = []

    def storm_post(
        url: str,
        _headers: dict[str, str],
        _payload: dict[str, Any],
        _timeout: float,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        calls.append(url)
        return 429, {"error": "rate_limited"}, {"retry-after": "0.01"}

    llm = LlmClient(
        config=CoreLlmConfig(primary="ollama", timeout_s=2.0, max_retries=2),
        http_post=storm_post,
        sleep_fn=lambda s: sleeps.append(s),
    )
    app = create_app(cfg, credential_store=InMemoryCredentialStore(), llm_client=llm, enable_scheduler=False)
    llm.audit_logger = app.state.audit_logger

    try:
        with TestClient(app) as client:
            with pytest.raises(LlmError) as exc_info:
                llm.complete(system_prompt="s", user_prompt="u")
            assert exc_info.value.rate_limited is True
            # 3 providers * (1 initial + 2 retries) = 9 bounded calls
            assert len(calls) == 9
            assert len(sleeps) == 6
            assert all(llm.provider_health[p] == "rate_limited" for p in ("ollama", "openrouter", "gemini"))

            # AgentLoop handles LLM outage gracefully without crashing
            run_res = client.post("/core/run", json={"goal": "Test 429 storm"}).json()
            assert run_res["outcome"] == "llm_unavailable"

            status = client.get("/status").json()
            assert status["runs_started"] == 1
            assert status["runs_failed"] == 1
            assert status["last_error"] is not None
            assert status["provider_health"]["ollama"] == "rate_limited"
    finally:
        _close_app_loggers(app)


def test_every_high_risk_tool_blocked_without_approval_and_executes_when_approved(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    victim = ws / "delete_me.txt"
    victim.write_text("bye", encoding="utf-8")

    app = create_app(cfg, credential_store=InMemoryCredentialStore(), enable_scheduler=False)
    try:
        tools = app.state.tool_registry
        gate = app.state.approval_gate

        cases: list[tuple[str, dict[str, Any]]] = [
            ("files.delete", {"path": "delete_me.txt"}),
            ("gmail.send", {"to": "a@b.com", "subject": "Hi", "body": "Body"}),
            ("outlook.send", {"to": "a@b.com", "subject": "Hi", "body": "Body"}),
            ("whatsapp.send", {"to": "+15550100", "body": "Hi"}),
            ("shell.run", {"command": "echo hello_safe_cmd"}),
        ]

        for tool_name, args in cases:
            blocked = tools.execute(tool_name, args)
            assert blocked["allowed"] is False, f"{tool_name} was not blocked!"
            assert blocked["status"] == "blocked_pending_approval"
            ticket = blocked["ticket"]

            # Wrong hash must fail
            with pytest.raises(ApprovalRequiredError):
                gate.approve(ticket["approval_id"], expected_hash="0" * 64)

            # Exact approval allows execution
            gate.approve(ticket["approval_id"], expected_hash=ticket["payload_hash"])
            executed = tools.execute(tool_name, args, approval_id=ticket["approval_id"])
            assert executed.get("status") in ("file_deleted", "sent", "ok")

        assert not victim.exists()
    finally:
        _close_app_loggers(app)


def test_redaction_across_audit_and_run_logs(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    secret_a = "sk-proj-supersecretkey1234567890"
    secret_b = "AIzaSySecretTokenValue123456789012"
    secret_c = "ya29.a0AfB_secret_oauth_token_12345"

    app = create_app(cfg, credential_store=InMemoryCredentialStore(), enable_scheduler=False)
    try:
        app.state.audit_logger.record(
            actor="test",
            action="secret_check",
            payload={
                "api_key": secret_a,
                "nested": {"token": secret_b, "note": f"Bearer {secret_c}"},
            },
            result=f"done {secret_a}",
        )
        audit_raw = cfg.core.audit_log_path.read_text(encoding="utf-8")
        assert secret_a not in audit_raw
        assert secret_b not in audit_raw
        assert secret_c not in audit_raw
        assert "[REDACTED]" in audit_raw
    finally:
        _close_app_loggers(app)


def test_circuit_breaker_and_token_budget_and_restart_resume(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)

    def failing_verify_post(_url, _headers, payload, _timeout):
        sys_p = str(payload["messages"][0]["content"])
        if '"steps"' in sys_p:
            content = json.dumps(
                {
                    "goal": "Trigger breaker",
                    "steps": [
                        {"n": 1, "action": "s1", "tool": "memory.remember", "args": {"text": "x1"}, "expect": "ok", "risk": "low"},
                        {"n": 2, "action": "s2", "tool": "memory.remember", "args": {"text": "x2"}, "expect": "ok", "risk": "low"},
                        {"n": 3, "action": "s3", "tool": "memory.remember", "args": {"text": "x3"}, "expect": "ok", "risk": "low"},
                    ],
                    "done_when": "done",
                }
            )
        elif '"fix_hint"' in sys_p:
            content = json.dumps({"ok": False, "evidence": "always fail", "fix_hint": "retry"})
        else:
            content = "lesson: Circuit breaker trips after 2 consecutive failures.\nnext: inspect logs"
        return 200, {"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 100, "completion_tokens": 50}}, {}

    llm1 = LlmClient(config=CoreLlmConfig(primary="ollama", timeout_s=2.0), http_post=failing_verify_post)
    app1 = create_app(cfg, credential_store=InMemoryCredentialStore(), llm_client=llm1, enable_scheduler=False)
    try:
        with TestClient(app1) as c1:
            goal = c1.post("/core/goal", json={"title": "VLSI Unit 1 prep", "priority": 1}).json()
            c1.post("/core/remember", json={"text": "Persist across restart", "kind": "fact"})
            res = c1.post("/core/run", json={"goal": "Trigger breaker", "goal_id": goal["id"]}).json()
            assert res["outcome"] == "circuit_open"

            # Budget tokens check
            res_tok = c1.post(
                "/core/run",
                json={"goal": "Budget cap", "max_tokens": 100},
            ).json()
            assert res_tok["outcome"] == "budget_tokens_exceeded"
    finally:
        _close_app_loggers(app1)

    # Restart a fresh app instance on the same bridge_root and verify state survives
    app2 = create_app(cfg, credential_store=InMemoryCredentialStore(), enable_scheduler=False)
    try:
        with TestClient(app2) as c2:
            goals = c2.get("/core/goals").json()
            assert goals["count"] == 1
            assert goals["goals"][0]["title"] == "VLSI Unit 1 prep"
            recalled = c2.post("/core/recall", json={"query": "Persist across restart", "k": 3}).json()
            assert recalled["count"] >= 1
            st = c2.get("/status").json()
            assert st["runs_started"] == 2
            assert st["runs_failed"] == 2
            assert st["table_counts"]["memories"] >= 2
            # Idempotent re-init check
            app2.state.core_db.initialize()
            assert app2.state.core_db.user_version() >= 2
    finally:
        _close_app_loggers(app2)
    _ = (UTC, datetime, os, time)
