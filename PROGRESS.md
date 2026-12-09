# Jarvis Core Progress

## Milestone Status
- [x] **M0: Scaffold** — SQLite schema (`SCHEMA.sql`), `CoreConfig`, `CoreDatabase`, `AuditLogger`, `KillSwitch`, `/health`, `/status`, `/kill`, `/kill/reset`, `ARCHITECTURE.md`, `tests/test_core_m0.py`
- [x] **M1: Memory + Brief** — Memory store/recall, Second Brain + read-only Jarvis data reader, `/brief`
- [x] **M2: Agent Loop** — Planner -> Executor -> Verifier -> Reflector + budgets + circuit breaker
- [x] **M3: Scheduler + Proactivity** — APScheduler triggers, nudge scoring, local VoiceStudio/OmniVoice TTS
- [x] **M4: MCP Bridge** — Expose `core.*` MCP tools to Jarvis
- [x] **M5: Hardening** — Ollama primary routing, 429 retry/backoff fallback, redaction & eval suite
- [x] **M6: Handoff** — `RUNBOOK.md`, `DEMO.md`, soak test, Definition-of-Done demo

## M0 Verification Log (2026-12-10)
- `.\.venv\Scripts\pytest.exe -v tests\test_core_m0.py`: **6 passed in 2.06s**
  - `test_schema_creates_all_eight_tables`: Verified all 8 SQLite tables (`goals`, `tasks`, `memories`, `events`, `nudges`, `runs`, `approvals`, `audit`).
  - `test_health_and_status_return_200`: Verified `GET /health` (`200`, `status=ok`, `db_ok=true`, `halted=false`) and `GET /status` (`tables`, `table_counts`, `recent_audit`).
  - `test_stop_file_halts_dummy_loop_under_2s`: Verified `STOP` file halts an active background loop in `< 2.0s`.
  - `test_post_kill_halts_dummy_loop_under_2s_and_audits`: Verified `POST /kill` halts an active background loop in `< 2.0s` and `POST /kill/reset` respects `STOP` file presence (`409` while present).
  - `test_audit_logger_redacts_secrets_and_writes_jsonl`: Verified secret redaction in `data/audit.jsonl` and SQLite `audit` table.
  - `test_core_config_rejects_external_db_path`: Verified containment validation for `CoreConfig`.
- `.\.venv\Scripts\pytest.exe -v`: **52 passed in 6.45s** (46 existing JarvisBridge tests + 6 new M0 tests).
- `.\.venv\Scripts\ruff.exe check src tests`: **All checks passed!**
- `.\.venv\Scripts\python.exe -m jarvis_bridge.cli health`: Returned `status=ready` (`gmail`, `files`, `screen` ready; `outlook`, `whatsapp` unconfigured).
- Live `uvicorn` loopback smoke test (`127.0.0.1:8766`): Verified `GET /health` (`200`), `GET /status`, `POST /kill`, and runtime creation of `data/core.db` + `data/audit.jsonl` (note: pre-existing PID `2736` on `127.0.0.1:8765` was left untouched).

## P1 (M1) Verification Log (2026-12-10)
- `.\.venv\Scripts\pytest.exe -v tests\test_core_m1.py`: **3 passed in 2.16s** (embedding fallback, memory round-trip + dedupe + read-only `memory.json` import, 5-bullet sourced `/brief` + `/core/memory` + `/core/remember` + `/core/recall`).
- `.\.venv\Scripts\pytest.exe -q`: **58 passed** (55 prior + 3 P1 tests).

## P2 (M2) Verification Log (2026-12-10)
- `.\.venv\Scripts\pytest.exe -v tests\test_core_m2.py`: **5 passed in 3.68s** (JSON repair, organize temp folder dry-run->approve, summarize local PDF, draft reply + high-risk block + shell deny-list, budget caps + mid-run kill `< 2s`).
- `.\.venv\Scripts\pytest.exe -q`: **63 passed** (58 prior + 5 P2 tests).

## P3 (M3) Verification Log (2026-12-10)
- `.\.venv\Scripts\pytest.exe -v tests\test_core_m3.py`: **3 passed in 3.84s** (5 APScheduler persistent jobs in `scheduler.db`, VIP email nudge + spoken `< 60s`, 20-min rate limit, dedupe, quiet hours, long-build suppression, VoiceEngine fallback without false `spoken=True`).
- `.\.venv\Scripts\pytest.exe -q`: **66 passed** (63 prior + 3 P3 tests). `ruff check src tests`: **All checks passed!**

## P4 (M4) Verification Log (2026-12-10)
- `.\.venv\Scripts\pytest.exe -v tests\test_core_m4.py tests\test_mcp_stdio.py`: **3 passed in 6.25s** (all 12 `core.*` MCP tools + valid JSON schemas, `/mcp` HTTP JSON-RPC round-trip + `core.kill` block, `mcp-stdio` round-trip for `core.remember`/`core.recall`/`core.get_brief`/`core.set_goal`/`core.list_goals`/`core.status`, and `jarvisbridge` 37-tool `verify-stdio` handshake).
- `.\.venv\Scripts\pytest.exe -q`: **68 passed** (66 prior + 2 P4 tests). `ruff check src tests`: **All checks passed!**

## P5 (M5) Verification Log (2026-12-10)
- `.\.venv\Scripts\python.exe tests\eval_core.py`: **EVAL SCORE: 5/5 (100.0%)** (`morning_brief`, `vip_email_nudge`, `multi_day_goal_plan`, `destructive_blocked`, `kill_mid_run`).
- `.\.venv\Scripts\pytest.exe -q`: **72 passed** (68 prior + 4 P5 tests).

## P6 (M6) Verification Log (2026-12-10)
- Created [RUNBOOK.md](RUNBOOK.md), [DEMO.md](DEMO.md), [BUILD_REPORT.md](BUILD_REPORT.md), and updated [ARCHITECTURE.md](ARCHITECTURE.md).
- Live 10-minute soak (`127.0.0.1:8766`): `duration_s=615.0`, `iterations=20`, `errors=0`, `threads=5->6`, `cpu_seconds=7.531` (`1.225%`), `db_size_kb=124.0`, `kill_elapsed_s=0.031`.
- `.\.venv\Scripts\pytest.exe -q`: **72 passed in 21.84s**.
- `.\.venv\Scripts\python.exe tests\eval_core.py`: **EVAL SCORE: 5/5 (100.0%)**.
- `.\.venv\Scripts\ruff.exe check src tests`: **All checks passed!**
- `.\.venv\Scripts\jarvis-bridge.exe verify-stdio`: **`ok=true`, `tool_count=37`**.
