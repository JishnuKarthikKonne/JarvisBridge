# Jarvis Core Architecture

Jarvis Core extends [JarvisBridge](file:///C:/Users/jishn/Projects/JarvisBridge/README.md) on `127.0.0.1:8765` to provide an always-on, approval-gated autonomy layer around the closed-source Jarvis desktop app (`C:\Users\jishn\AppData\Local\Jarvis`).

## System Boundaries
- **Zero Jarvis Modification:** `C:\Users\jishn\AppData\Local\Jarvis` and `C:\Users\jishn\Jarvis` are never mutated. Jarvis Core reads only `C:\Users\jishn\Jarvis\Data\memory.json` (read-only idempotent import) and exposes 12 `core.*` tools to Jarvis over MCP (`stdio` / loopback HTTP `/mcp`).
- **Loopback Only:** FastAPI + uvicorn binds strictly to `127.0.0.1` (`ServiceConfig`).
- **Global Kill Switch (< 2s):** `KillSwitch` monitors `<bridge_root>\STOP`, `C:\Users\jishn\JarvisCore\STOP`, `POST /kill`, and MCP `core.kill`. `AgentLoop` checks `kill_switch.wait_or_stop()` between turns and before every tool call.
- **Approval Gate & Redacted Audit:** `low` tools execute immediately; `med` tools preview via `ApprovalGate`; `high` destructive tools (`files.delete`, `gmail.send`, `outlook.send`, `whatsapp.send`, `shell.run`) hard-block until exact `approval_id` + SHA-256 `payload_hash` approval. All events append to `data/audit.jsonl` and SQLite `audit` with secret scrubbing.

## Closed-Loop Autonomy

```mermaid
flowchart LR
    OBS["1. Observe (Events / Second Brain / Mail)"] --> RET["2. Retrieve (SQLite Memories + Goals)"]
    RET --> PLAN["3. Plan (Ollama -> OpenRouter -> Gemini)"]
    PLAN --> ACT["4. Act (1 Step via ToolRegistry + ApprovalGate)"]
    ACT --> VER["5. Verify (Adversarial Evidence Check)"]
    VER -->|"Fail -> Retry / Replan / Breaker"| PLAN
    VER --> REF["6. Reflect (Store Lesson Memory)"]
    REF --> DEC["7. Decide (SuggestionScorer / Voice / Wait)"]
    DEC --> BUD["8. Budget & KillCheck (<2s STOP / /kill)"]
```

## Module Map (`src/jarvis_bridge/core/`)
- `db.py` + `SCHEMA.sql`: SQLite WAL database (`goals`, `tasks`, `memories`, `events`, `nudges`, `runs`, `approvals`, `audit`) with `PRAGMA user_version` migrations and `/status` metrics.
- `audit.py`: Append-only redacted JSONL (`data/audit.jsonl`) + SQLite `audit` writer.
- `kill_switch.py`: 100ms `STOP` sentinel watcher + `POST /kill` + interruptible waits.
- `embeddings.py`: Ollama `/api/embeddings` with automatic fast-cooldown fallback to deterministic 128-dim hashed BoW vectors.
- `memory.py`: `MemoryStore` (`fact|episodic|lesson|preference`) with cosine + importance + recency ranking, SHA-256 dedupe, and read-only `memory.json` import.
- `brief.py`: `SecondBrainReader` (`_context`, `_research`, `projects`) + 5-bullet grounded `BriefWriter` (`data/briefs/brief-YYYY-MM-DD.md`).
- `llm.py`: `LlmClient` routing `ollama -> openrouter -> gemini` with 429 exponential backoff + jitter, per-call caps, and 1 JSON repair attempt.
- `prompts.py`: Verbatim system prompts for all 7 roles (`PROMPTS.md`).
- `tools.py`: `ToolRegistry` wrapping existing JarvisBridge adapters + bounded `pdf.extract_text`, `files.move`, `shell.run` (deny-listed), and `web.fetch`.
- `loop.py`: `GoalManager` + 8-step `AgentLoop` with 1 retry -> replan -> escalate, 2-failure circuit breaker, and turn/token/time budgets.
- `suggestions.py`: `SuggestionEngine` with threshold (`0.75`), 20-min rate limit, dedupe hash, quiet hours (`22:00-07:00`), and build-silence guard.
- `voice.py`: `VoiceEngine` (`OmniVoice -> Windows SAPI -> log_only`) reporting truthful `spoken` flags.
- `scheduler.py`: `CoreScheduler` (`APScheduler` + `data/scheduler.db`) running 5 persistent proactive jobs.
- `mcp_tools.py`: Registers all 12 `core.*` tools onto `MCPServer` (`stdio` + `/mcp`, 37 tools total).
