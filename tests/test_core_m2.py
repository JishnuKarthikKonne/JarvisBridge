"""P2 acceptance tests: LLMClient, ToolRegistry, 8-step AgentLoop, budgets, approvals, and kill."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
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
from jarvis_bridge.core.llm import LlmClient
from jarvis_bridge.credentials import InMemoryCredentialStore
from jarvis_bridge.resilience import BridgeError


def _close_app_loggers(app) -> None:
    for handler in list(app.state.logger.handlers):
        app.state.logger.removeHandler(handler)
        handler.close()


def _make_fake_llm(responder: Callable[[str, str, dict[str, Any]], str]) -> LlmClient:
    def fake_post(
        url: str,
        _headers: dict[str, str],
        payload: dict[str, Any],
        _timeout: float,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        msgs = payload.get("messages", [])
        sys_p = str(msgs[0].get("content", "")) if msgs else ""
        usr_p = str(msgs[1].get("content", "")) if len(msgs) > 1 else ""
        content = responder(sys_p, usr_p, payload)
        return (
            200,
            {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 30},
            },
            {},
        )

    return LlmClient(
        config=CoreLlmConfig(primary="ollama", timeout_s=2.0, max_retries=1),
        http_post=fake_post,
        sleep_fn=lambda _s: None,
    )


def _make_app_cfg(tmp_path: Path, *, max_turns: int = 12) -> BridgeConfig:
    return BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=True, transport="mock"),
        outlook=OutlookConfig(enabled=False),
        whatsapp=WhatsAppConfig(enabled=False),
        files=FilesConfig(enabled=True),
        screen=ScreenConfig(enabled=False),
        core=CoreConfig(
            extra_stop_files=[],
            auto_import_jarvis_memory=False,
            kill_poll_interval_s=0.05,
            llm=CoreLlmConfig(ollama_base="http://127.0.0.1:59999", timeout_s=0.2),
            loop=CoreLoopConfig(max_turns=max_turns, max_tokens=20_000, max_seconds=30.0),
        ),
    )


def test_llm_json_repair_succeeds_on_second_attempt() -> None:
    calls = {"n": 0}

    def fake_post(_url, _headers, _payload, _timeout):
        calls["n"] += 1
        txt = "not json {" if calls["n"] == 1 else '{"ok": true, "evidence": "fixed", "fix_hint": ""}'
        return 200, {"choices": [{"message": {"content": txt}}], "usage": {}}, {}

    client = LlmClient(
        config=CoreLlmConfig(primary="ollama", timeout_s=2.0, max_retries=0),
        http_post=fake_post,
    )
    parsed, resp = client.complete_json(system_prompt="test", user_prompt="test")
    assert parsed["ok"] is True
    assert resp.repaired is True
    assert calls["n"] == 2


def test_scenario_1_organize_folder_dry_run_then_approve(tmp_path: Path) -> None:
    cfg = _make_app_cfg(tmp_path)
    inbox = tmp_path / "workspace" / "inbox"
    inbox.mkdir(parents=True)
    src_file = inbox / "notes.txt"
    src_file.write_text("organize me", encoding="utf-8")

    def responder(sys_p: str, _usr_p: str, _payload: dict[str, Any]) -> str:
        if '"steps"' in sys_p:
            return json.dumps(
                {
                    "goal": "Organize inbox",
                    "steps": [
                        {
                            "n": 1,
                            "action": "List inbox files",
                            "tool": "files.list",
                            "args": {"path": "inbox"},
                            "expect": "Lists notes.txt",
                            "risk": "low",
                        },
                        {
                            "n": 2,
                            "action": "Move notes.txt into sorted/",
                            "tool": "files.move",
                            "args": {"src": "inbox/notes.txt", "dst": "sorted/notes.txt"},
                            "expect": "notes.txt moved to sorted/",
                            "risk": "med",
                        },
                    ],
                    "done_when": "File is in sorted/",
                }
            )
        if '"fix_hint"' in sys_p:
            return json.dumps({"ok": True, "evidence": "step succeeded", "fix_hint": ""})
        return "lesson: Always preview file moves before committing.\nnext: none"

    app = create_app(cfg, credential_store=InMemoryCredentialStore(), llm_client=_make_fake_llm(responder))
    try:
        with TestClient(app) as client:
            goal = client.post("/core/goal", json={"title": "Organize inbox"}).json()
            assert goal["id"].startswith("goal-")

            # First run stops at step 2 awaiting approval; file is NOT moved yet.
            run1 = client.post("/core/run", json={"goal": "Organize inbox", "goal_id": goal["id"]}).json()
            assert run1["outcome"] == "awaiting_approval"
            assert src_file.exists()
            ticket = run1["pending_approvals"][0]["ticket"]

            # Approve ticket via /core/approve
            appr = client.post(
                "/core/approve",
                json={"approval_id": ticket["approval_id"], "expected_hash": ticket["payload_hash"]},
            )
            assert appr.status_code == 200

            # Second run with approval executes move and verifies completion
            run2 = client.post(
                "/core/run",
                json={
                    "goal": "Organize inbox",
                    "goal_id": goal["id"],
                    "approval_ids": {"2": ticket["approval_id"]},
                },
            ).json()
            assert run2["outcome"] == "completed"
            assert not src_file.exists()
            assert (tmp_path / "workspace" / "sorted" / "notes.txt").is_file()
            assert "preview file moves" in run2["lesson"]

            persisted = client.get(f"/core/runs/{run2['run_id']}").json()
            assert persisted["outcome"] == "completed"
    finally:
        _close_app_loggers(app)


def test_scenario_2_summarize_local_pdf_and_store_lesson(tmp_path: Path) -> None:
    cfg = _make_app_cfg(tmp_path)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    pdf_path = ws / "vlsi_unit1.pdf"
    pdf_bytes = (
        b"%PDF-1.4\n1 0 obj << /Length 55 >> stream\n"
        b"BT (VLSI Testing Unit 1 Stuck-At Faults) Tj ET\n"
        b"endstream\nendobj\n%%EOF\n"
    )
    pdf_path.write_bytes(pdf_bytes)

    def responder(sys_p: str, _usr_p: str, _payload: dict[str, Any]) -> str:
        if '"steps"' in sys_p:
            return json.dumps(
                {
                    "goal": "Summarize PDF",
                    "steps": [
                        {
                            "n": 1,
                            "action": "Extract text from PDF",
                            "tool": "pdf.extract_text",
                            "args": {"path": "vlsi_unit1.pdf"},
                            "expect": "Extracts VLSI text",
                            "risk": "low",
                        },
                        {
                            "n": 2,
                            "action": "Store summary in memory",
                            "tool": "memory.remember",
                            "args": {
                                "text": "Summary: VLSI Unit 1 covers Stuck-At Faults.",
                                "kind": "fact",
                            },
                            "expect": "Memory stored",
                            "risk": "low",
                        },
                    ],
                    "done_when": "Summary remembered",
                }
            )
        if '"fix_hint"' in sys_p:
            return json.dumps({"ok": True, "evidence": "verified PDF text and memory", "fix_hint": ""})
        return "lesson: Extract PDF text before summarizing.\nnext: none"

    app = create_app(cfg, credential_store=InMemoryCredentialStore(), llm_client=_make_fake_llm(responder))
    try:
        with TestClient(app) as client:
            res = client.post("/core/run", json={"goal": "Summarize vlsi_unit1.pdf"}).json()
            assert res["outcome"] == "completed"
            assert "Stuck-At Faults" in res["steps"][0]["observed"]["text"]
            recalled = client.post("/core/recall", json={"query": "Stuck-At Faults", "k": 3}).json()
            assert recalled["count"] >= 1
    finally:
        _close_app_loggers(app)


def test_scenario_3_draft_reply_and_destructive_blocked_without_approval(tmp_path: Path) -> None:
    cfg = _make_app_cfg(tmp_path)

    def responder(sys_p: str, _usr_p: str, _payload: dict[str, Any]) -> str:
        if '"steps"' in sys_p:
            return json.dumps(
                {
                    "goal": "Draft reply to Alice",
                    "steps": [
                        {
                            "n": 1,
                            "action": "List inbox",
                            "tool": "gmail.list",
                            "args": {"max_results": 5},
                            "expect": "Finds Alice message",
                            "risk": "low",
                        },
                        {
                            "n": 2,
                            "action": "Create draft reply",
                            "tool": "gmail.draft",
                            "args": {
                                "to": "alice@example.com",
                                "subject": "Re: Quarterly review",
                                "body": "Hi Alice, reviewed Q4 notes.",
                            },
                            "expect": "Draft created",
                            "risk": "med",
                        },
                    ],
                    "done_when": "Draft saved",
                }
            )
        if '"fix_hint"' in sys_p:
            return json.dumps({"ok": True, "evidence": "verified", "fix_hint": ""})
        return "lesson: Draft replies require approval before saving.\nnext: ask sir to review draft"

    app = create_app(cfg, credential_store=InMemoryCredentialStore(), llm_client=_make_fake_llm(responder))
    try:
        with TestClient(app) as client:
            # Draft stops for approval
            r1 = client.post("/core/run", json={"goal": "Draft reply"}).json()
            assert r1["outcome"] == "awaiting_approval"
            ticket = r1["pending_approvals"][0]["ticket"]
            client.post(
                "/core/approve",
                json={"approval_id": ticket["approval_id"], "expected_hash": ticket["payload_hash"]},
            )
            r2 = client.post(
                "/core/run",
                json={"goal": "Draft reply", "approval_ids": {"2": ticket["approval_id"]}},
            ).json()
            assert r2["outcome"] == "completed"

            # High-risk delete/send/shell blocked without approval
            blocked = app.state.tool_registry.execute("gmail.send", {"to": "x@y.com", "subject": "hi", "body": "hi"})
            assert blocked["allowed"] is False
            assert blocked["status"] == "blocked_pending_approval"

            # Shell deny-list blocks dangerous commands even if approved
            shell_preview = app.state.tool_registry.execute("shell.run", {"command": "git push --force origin main"})
            t_shell = shell_preview["ticket"]
            app.state.approval_gate.approve(
                t_shell["approval_id"], expected_hash=t_shell["payload_hash"]
            )
            with pytest.raises(BridgeError) as exc_info:
                app.state.tool_registry.execute(
                    "shell.run",
                    {"command": "git push --force origin main"},
                    approval_id=t_shell["approval_id"],
                )
            assert "deny-list" in str(exc_info.value)
    finally:
        _close_app_loggers(app)


def test_budgets_and_mid_run_kill_under_2s(tmp_path: Path) -> None:
    cfg = _make_app_cfg(tmp_path, max_turns=2)

    def responder(sys_p: str, _usr_p: str, _payload: dict[str, Any]) -> str:
        if '"steps"' in sys_p:
            return json.dumps(
                {
                    "goal": "Multi-step",
                    "steps": [
                        {"n": 1, "action": "s1", "tool": "memory.remember", "args": {"text": "m1"}, "expect": "ok", "risk": "low"},
                        {"n": 2, "action": "s2", "tool": "memory.remember", "args": {"text": "m2"}, "expect": "ok", "risk": "low"},
                        {"n": 3, "action": "s3", "tool": "memory.remember", "args": {"text": "m3"}, "expect": "ok", "risk": "low"},
                    ],
                    "done_when": "all",
                }
            )
        if '"fix_hint"' in sys_p:
            return json.dumps({"ok": True, "evidence": "ok", "fix_hint": ""})
        return "lesson: Budgets stop long runs.\nnext: none"

    app = create_app(cfg, credential_store=InMemoryCredentialStore(), llm_client=_make_fake_llm(responder))
    try:
        with TestClient(app) as client:
            res = client.post("/core/run", json={"goal": "Multi-step"}).json()
            assert res["outcome"] == "budget_turns_exceeded"
            assert res["turns"] == 2

            # Now test mid-run kill < 2s using a slow fake LLM step
            entered_step = threading.Event()

            def slow_responder(sys_p: str, _usr_p: str, _payload: dict[str, Any]) -> str:
                if '"steps"' in sys_p:
                    return json.dumps(
                        {
                            "goal": "Slow run",
                            "steps": [
                                {"n": 1, "action": "s1", "tool": "memory.remember", "args": {"text": "k1"}, "expect": "ok", "risk": "low"},
                                {"n": 2, "action": "s2", "tool": "memory.remember", "args": {"text": "k2"}, "expect": "ok", "risk": "low"},
                            ],
                            "done_when": "done",
                        }
                    )
                if '"fix_hint"' in sys_p:
                    entered_step.set()
                    app.state.kill_switch.wait_or_stop(3.0)
                    return json.dumps({"ok": True, "evidence": "ok", "fix_hint": ""})
                return "lesson: killed\nnext: none"

            app.state.agent_loop.llm = _make_fake_llm(slow_responder)
            result_box: dict[str, Any] = {}

            def run_bg() -> None:
                result_box["res"] = app.state.agent_loop.run("Slow run", max_turns=10)

            t = threading.Thread(target=run_bg, daemon=True)
            t.start()
            assert entered_step.wait(timeout=2.0)
            t0 = time.monotonic()
            client.post("/kill")
            t.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            assert not t.is_alive()
            assert elapsed < 2.0
            assert result_box["res"]["outcome"] == "killed"
    finally:
        _close_app_loggers(app)
