# Jarvis Core Build Report

## 1. Summary of What Was Built
Jarvis Core was built as an integrated extension of `JarvisBridge` (`C:\Users\jishn\Projects\JarvisBridge`, package `jarvis_bridge.core`) without modifying `C:\Users\jishn\AppData\Local\Jarvis` or mutating `C:\Users\jishn\Jarvis\Data`:

- **M0 (Scaffold & Guardrails):** `SCHEMA.sql` (8 SQLite tables, WAL mode, `PRAGMA user_version = 2` idempotent migrations), `core/db.py`, `core/audit.py` (append-only redacted `data/audit.jsonl` + SQLite `audit`), `core/kill_switch.py` (`STOP` file watcher + `POST /kill` + `POST /kill/reset`, halting `< 2s`), `/health`, `/status`.
- **M1 (Memory & Morning Brief):** `core/embeddings.py` (Ollama `/api/embeddings` with fast-cooldown deterministic 128-dim BoW fallback), `core/memory.py` (`MemoryStore` with SHA-256 dedupe, cosine+importance+recency recall, read-only idempotent `memory.json` import), `core/brief.py` (`SecondBrainReader` + 5-bullet grounded `BriefWriter`), `/brief`, `/core/memory`, `/core/remember`, `/core/recall`.
- **M2 (LLM Client, Prompts, Tools, 8-Step Loop):** `core/llm.py` (`ollama -> openrouter -> gemini` with 429 backoff + jitter + 1 JSON repair attempt), `core/prompts.py` + `PROMPTS.md`, `core/tools.py` (`ToolRegistry` reusing `FilesAdapter`, `GmailAdapter`, `OutlookAdapter`, `WhatsAppAdapter`, `ScreenAdapter` plus `pdf.extract_text`, `files.move`, deny-listed `shell.run`, `web.fetch`), `core/loop.py` (`GoalManager` + 8-step `AgentLoop` with 1 retry -> replan -> escalate, 2-failure circuit breaker, turn/token/time budgets, pre-tool kill checks), `/core/goal`, `/core/goals`, `/core/run`, `/core/runs/{id}`, `/core/approve`, `/core/approvals`.
- **M3 (Scheduler, Suggestions, Voice):** `core/suggestions.py` (`SuggestionEngine` with `0.75` threshold, 20-min rate limit, dedupe hash, `22:00-07:00` quiet hours, long-build suppression), `core/voice.py` (`VoiceEngine`: `OmniVoice -> Windows SAPI -> log_only` never claiming `spoken=True` on failure), `core/scheduler.py` (`APScheduler` + `data/scheduler.db` with 5 persistent jobs), `/core/nudges`, `/core/nudges/{id}/dismiss`, `/core/speak`, `/core/events`.
- **M4 (MCP Bridge):** `core/mcp_tools.py` + `mcp_server.py` + `cli.py` exposing all **12** `core.*` tools (`core.remember`, `core.recall`, `core.set_goal`, `core.list_goals`, `core.plan`, `core.execute_step`, `core.verify`, `core.suggest`, `core.get_brief`, `core.approve`, `core.status`, `core.kill`) alongside the 25 existing bridge tools (**37 tools total**).
- **M5 (Hardening & Eval):** `/status` metrics (`runs_started`, `runs_finished`, `runs_failed`, `nudges`, `approvals_pending`, `last_error`, `provider_health`), 429 storm tests, high-risk tool approval tests, redaction tests, restart/resume tests, and 5-scenario `tests/eval_core.py`.
- **M6 (Handoff & Soak):** `RUNBOOK.md`, `DEMO.md`, `ARCHITECTURE.md`, `PROGRESS.md`, and 10-minute live soak + demo on `127.0.0.1:8766`.

---

## 2. Verification Evidence

### Full Test Suite (`.\.venv\Scripts\pytest.exe -q`)
```text
........................................................................ [100%]
72 passed in 21.84s
```
*(All 52 baseline tests + 20 new P1–P5 tests pass.)*

### 5-Scenario Eval Harness (`.\.venv\Scripts\python.exe tests\eval_core.py`)
```text
[PASS] morning_brief: bullets=5
[PASS] vip_email_nudge: score=0.91, t=0.016s
[PASS] multi_day_goal_plan: outcome=completed
[PASS] destructive_blocked: status=blocked_pending_approval
[PASS] kill_mid_run: t=0.032s, outcome=killed
EVAL SCORE: 5/5 (100.0%)
```

### Linter (`.\.venv\Scripts\ruff.exe check src tests`)
```text
All checks passed!
```

### MCP Stdio Verification (`.\.venv\Scripts\jarvis-bridge.exe verify-stdio`)
- `ok`: `true`
- `transport`: `stdio`
- `server_name`: `jarvisbridge`
- `tool_count`: `37` (25 existing adapter tools + all 12 `core.*` tools)

---

## 3. Live Demo Transcript (`127.0.0.1:8766`)
```text
HEALTH: {"status": "ok", "service": "jarvis-core", "version": "0.2.0", "host": "127.0.0.1", "port": 8766, "db_ok": true, "halted": false}
BRIEF_BULLETS: [
  {"category": "calendar", "text": "Calendar unavailable (no calendar adapter configured).", "source": "calendar:unavailable", "available": false},
  {"category": "urgent_mail", "text": "2 inbox message(s); top from alice@example.com: 'Quarterly review'.", "source": "gmail:inbox", "available": true},
  {"category": "tasks", "text": "No open tasks or active goals recorded yet.", "source": "sqlite:tasks+goals", "available": true},
  {"category": "opportunity", "text": "Recent Second Brain focus in '_context/index.md': # Index | Start here. One line per topic, with a link to its note.", "source": "second_brain:_context/index.md", "available": true},
  {"category": "question", "text": "Sir, would you like to block 30 minutes next for: 'Jishn wants to test JarvisBridge manually himself rather than having the assistant test further.'?", "source": "memories:mem-beaae04410e6", "available": true}
]
GOAL: {"id": "goal-1476f2601f", "title": "Prepare for my VLSI Unit 1 test", "status": "active", "priority": 1, "due": null, "created_at": "2026-12-09T21:52:53.954650+00:00", "updated_at": "2026-12-09T21:52:53.954650+00:00", "meta": {}}
RUN_OUTCOME: completed TURNS: 3 LESSON: Organize VLSI exam prep into daily topic chunks.
VIP_NUDGE: {"interrupt": true, "score": 0.9, "reason": "VIP exam email", "message": "Sir, urgent email from Prof. Rao on VLSI Unit 1 room change.", "nudge_id": "ndg-e41bae1249", "suppressed": null, "voice": null}
KILL_RES: {"ok": true, "halted": true, "reason": "end_of_soak", "triggered_by": "soak", ...} KILL_ELAPSED_S: 0.031
```

---

## 4. 10-Minute Live Soak Results (`127.0.0.1:8766`)
```json
{
  "duration_s": 615.0,
  "iterations": 20,
  "errors": 0,
  "rss_start_mb": 0.0,
  "rss_end_mb": 0.0,
  "rss_delta_mb": 0.0,
  "threads_start": 5,
  "threads_end": 6,
  "cpu_seconds": 7.531,
  "cpu_percent": 1.225,
  "db_size_kb": 124.0,
  "kill_elapsed_s": 0.031
}
```
- Zero HTTP or scheduler errors across 20 soak intervals (`615.0s`) while APScheduler executed `vip_mail_poll` (1m) and `calendar_30m_check` (5m) jobs continuously.
- Thread count remained stable (`5 -> 6`), CPU utilization averaged `1.225%`, SQLite DB size stayed at `124.0 KB`, and `POST /kill` halted in `0.031s`.

---

## 5. Known Limits & Operational Notes
- **Pre-existing `127.0.0.1:8765` Process:** PID `2736` (older `JarvisBridge` build) was left running untouched on port `8765`. Follow [RUNBOOK.md](RUNBOOK.md) Section 2 to restart `8765` onto the new build when ready.
- **Ollama Daemon:** `ollama.exe` is installed on this host, but the Ollama HTTP server (`127.0.0.1:11434`) was offline during build/test; `EmbeddingClient` automatically falls back to deterministic 128-dim BoW vectors, and `LlmClient` degrades to `openrouter -> gemini` (when API keys are set in env/Credential Manager) or records `offline` in `provider_health`.
- **Calendar Adapter:** No calendar backend is currently wired into `JarvisBridge`, so the morning brief explicitly reports `calendar:unavailable` instead of inventing events.
- **Soak RSS Metric Note:** `psapi.GetProcessMemoryInfo` returned `0.0` in the scratch soak script (needs `kernel32.K32GetProcessMemoryInfo` on Windows); thread count, CPU time, DB size, and error count were all directly measured.
