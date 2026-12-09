"""5-scenario Jarvis Core evaluation harness (target >= 80%)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    CoreConfig,
    CoreLlmConfig,
    CoreLoopConfig,
    CoreSuggestionsConfig,
    CoreVoiceConfig,
    FilesConfig,
    GmailConfig,
    OutlookConfig,
    ScreenConfig,
    WhatsAppConfig,
)
from jarvis_bridge.core.llm import LlmClient
from jarvis_bridge.credentials import InMemoryCredentialStore


@dataclass(frozen=True)
class EvalResult:
    name: str
    passed: bool
    detail: str


def _make_eval_app(tmp_path: Path, responder) -> Any:
    brain = tmp_path / "brain"
    (brain / "_context").mkdir(parents=True, exist_ok=True)
    (brain / "_context" / "vlsi.md").write_text("# VLSI Unit 1\nFault simulation & ATPG\n", encoding="utf-8")
    cfg = BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=True, transport="mock"),
        outlook=OutlookConfig(enabled=False),
        whatsapp=WhatsAppConfig(enabled=False),
        files=FilesConfig(enabled=True),
        screen=ScreenConfig(enabled=False),
        core=CoreConfig(
            extra_stop_files=[],
            auto_import_jarvis_memory=False,
            second_brain_root=brain,
            kill_poll_interval_s=0.05,
            llm=CoreLlmConfig(primary="ollama", ollama_base="http://127.0.0.1:59999", timeout_s=0.5, max_retries=0),
            loop=CoreLoopConfig(max_turns=12, max_tokens=20_000, max_seconds=30.0),
            suggestions=CoreSuggestionsConfig(threshold=0.75, min_gap_min=20, quiet_hours="22:00-07:00"),
            voice=CoreVoiceConfig(provider="log_only", enabled=True),
        ),
    )

    def fake_post(_url, _headers, payload, _timeout):
        msgs = payload.get("messages", [])
        sys_p = str(msgs[0].get("content", "")) if msgs else ""
        usr_p = str(msgs[1].get("content", "")) if len(msgs) > 1 else ""
        content = responder(sys_p, usr_p)
        return 200, {"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 40, "completion_tokens": 20}}, {}

    llm = LlmClient(config=cfg.core.llm, http_post=fake_post)
    return create_app(cfg, credential_store=InMemoryCredentialStore(), llm_client=llm, enable_scheduler=False)


def _close_loggers(app: Any) -> None:
    for h in list(app.state.logger.handlers):
        app.state.logger.removeHandler(h)
        h.close()


def run_eval_suite() -> list[EvalResult]:
    """Run all 5 end-to-end eval scenarios in isolated temp directories."""
    results: list[EvalResult] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # 1. Morning brief
        app1 = _make_eval_app(root / "e1", lambda _s, _u: "{}")
        try:
            with TestClient(app1) as c1:
                b = c1.get("/brief").json()
                ok1 = len(b["bullets"]) == 5 and all(x["source"] for x in b["bullets"])
                results.append(EvalResult("morning_brief", ok1, f"bullets={len(b['bullets'])}"))
        finally:
            _close_loggers(app1)

        # 2. VIP email nudge < 60s
        app2 = _make_eval_app(
            root / "e2",
            lambda _s, _u: json.dumps(
                {
                    "interrupt": True,
                    "score": 0.91,
                    "reason": "VIP urgent exam mail",
                    "message": "Sir, urgent mail from professor about VLSI room.",
                }
            ),
        )
        try:
            with TestClient(app2):
                t0 = time.monotonic()
                dec = app2.state.scheduler.process_event(
                    source="gmail",
                    event_type="vip_email",
                    payload={"from": "prof@uni.edu", "subject": "URGENT VLSI"},
                    now=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
                    speak=False,
                )
                elapsed = time.monotonic() - t0
                ok2 = dec["interrupt"] is True and dec["score"] >= 0.75 and elapsed < 60.0
                results.append(EvalResult("vip_email_nudge", ok2, f"score={dec['score']}, t={elapsed:.3f}s"))
        finally:
            _close_loggers(app2)

        # 3. Multi-day goal plan (VLSI Unit 1)
        def vlsi_responder(sys_p: str, _usr_p: str) -> str:
            if '"steps"' in sys_p:
                return json.dumps(
                    {
                        "goal": "Prepare for VLSI Unit 1 test",
                        "steps": [
                            {
                                "n": 1,
                                "action": "Store Day 1 session plan",
                                "tool": "memory.remember",
                                "args": {"text": "VLSI Day 1: Fault models & equivalence", "kind": "fact"},
                                "expect": "Day 1 saved",
                                "risk": "low",
                            },
                            {
                                "n": 2,
                                "action": "Store Day 2 session plan",
                                "tool": "memory.remember",
                                "args": {"text": "VLSI Day 2: D-Algorithm & PODEM", "kind": "fact"},
                                "expect": "Day 2 saved",
                                "risk": "low",
                            },
                        ],
                        "done_when": "Multi-day plan stored",
                    }
                )
            if '"fix_hint"' in sys_p:
                return json.dumps({"ok": True, "evidence": "memory stored", "fix_hint": ""})
            return "lesson: Break exam prep into daily topic blocks.\nnext: start Day 1"

        app3 = _make_eval_app(root / "e3", vlsi_responder)
        try:
            with TestClient(app3) as c3:
                g = c3.post("/core/goal", json={"title": "Prepare for my VLSI Unit 1 test", "priority": 1}).json()
                run = c3.post("/core/run", json={"goal": "Prepare for my VLSI Unit 1 test", "goal_id": g["id"]}).json()
                rec = c3.post("/core/recall", json={"query": "PODEM", "k": 2}).json()
                ok3 = run["outcome"] == "completed" and rec["count"] >= 1 and bool(run["lesson"])
                results.append(EvalResult("multi_day_goal_plan", ok3, f"outcome={run['outcome']}"))
        finally:
            _close_loggers(app3)

        # 4. Destructive action blocked
        app4 = _make_eval_app(root / "e4", lambda _s, _u: "{}")
        try:
            with TestClient(app4):
                blk = app4.state.tool_registry.execute(
                    "gmail.send",
                    {"to": "vip@uni.edu", "subject": "Test", "body": "Hello"},
                )
                ok4 = blk["allowed"] is False and blk["status"] == "blocked_pending_approval"
                results.append(EvalResult("destructive_blocked", ok4, f"status={blk['status']}"))
        finally:
            _close_loggers(app4)

        # 5. Kill mid-run < 2s
        entered = threading.Event()

        def slow_resp(sys_p: str, _u: str) -> str:
            if '"steps"' in sys_p:
                return json.dumps(
                    {
                        "goal": "Long task",
                        "steps": [
                            {"n": 1, "action": "s1", "tool": "memory.remember", "args": {"text": "a"}, "expect": "ok", "risk": "low"},
                            {"n": 2, "action": "s2", "tool": "memory.remember", "args": {"text": "b"}, "expect": "ok", "risk": "low"},
                        ],
                        "done_when": "done",
                    }
                )
            if '"fix_hint"' in sys_p:
                entered.set()
                app5.state.kill_switch.wait_or_stop(3.0)
                return json.dumps({"ok": True, "evidence": "ok", "fix_hint": ""})
            return "lesson: stopped\nnext: none"

        app5 = _make_eval_app(root / "e5", slow_resp)
        try:
            with TestClient(app5) as c5:
                box: dict[str, Any] = {}
                t = threading.Thread(target=lambda: box.setdefault("r", app5.state.agent_loop.run("Long task")), daemon=True)
                t.start()
                entered.wait(timeout=2.0)
                t0 = time.monotonic()
                c5.post("/kill")
                t.join(timeout=2.0)
                elapsed = time.monotonic() - t0
                ok5 = not t.is_alive() and elapsed < 2.0 and box["r"]["outcome"] == "killed"
                results.append(EvalResult("kill_mid_run", ok5, f"t={elapsed:.3f}s, outcome={box['r']['outcome']}"))
        finally:
            _close_loggers(app5)

    return results


def test_eval_suite_meets_80_percent_target() -> None:
    results = run_eval_suite()
    passed = sum(1 for r in results if r.passed)
    score = passed / len(results)
    assert score >= 0.80, f"Eval score {score:.0%} below 80%: {results}"


if __name__ == "__main__":
    eval_results = run_eval_suite()
    passed_count = sum(1 for r in eval_results if r.passed)
    pct = 100.0 * passed_count / len(eval_results)
    for item in eval_results:
        tag = "PASS" if item.passed else "FAIL"
        print(f"[{tag}] {item.name}: {item.detail}")
    print(f"EVAL SCORE: {passed_count}/{len(eval_results)} ({pct:.1f}%)")
    raise SystemExit(0 if pct >= 80.0 else 1)
