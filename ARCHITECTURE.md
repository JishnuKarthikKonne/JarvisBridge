# Jarvis Core Architecture

Jarvis Core extends [JarvisBridge](file:///C:/Users/jishn/Projects/JarvisBridge/README.md) on `127.0.0.1:8765` to add an autonomous, approval-gated closed loop around the existing closed-source Jarvis desktop application (`C:\Users\jishn\AppData\Local\Jarvis`).

## System Boundaries
- **Zero Jarvis Modification:** `C:\Users\jishn\AppData\Local\Jarvis` and `C:\Users\jishn\Jarvis` are never modified. Jarvis Core reads only allowlisted user metadata (`settings.json`, `memory.json`, `mcp.json`) and connects to Jarvis strictly via MCP (`stdio` / loopback HTTP).
- **Loopback Only:** FastAPI + uvicorn binds strictly to `127.0.0.1` (default port `8765`, validated by `ServiceConfig`).
- **Global Kill Switch (< 2s):** `KillSwitch` monitors `<bridge_root>\STOP`, `C:\Users\jishn\JarvisCore\STOP`, and `POST /kill` (and MCP `core.kill` in M4).
- **Redacted Audit Trail:** Every lifecycle event, kill trigger, tool action, and approval decision is recorded both in SQLite (`audit` table) and append-only `data/audit.jsonl` with automatic secret scrubbing.

## Closed-Loop Autonomy (Target M0–M6)

```mermaid
flowchart LR
    OBS["1. Observe (Events / Second Brain / Jarvis Data)"] --> RET["2. Retrieve (SQLite Memories + Goals)"]
    RET --> PLAN["3. Plan (LLM: Ollama Primary -> Cloud Fallback)"]
    PLAN --> ACT["4. Act (1 Step via ToolRegistry + ApprovalGate)"]
    ACT --> VER["5. Verify (Adversarial Evidence Check)"]
    VER -->|"Fail -> Retry / Replan"| PLAN
    VER --> REF["6. Reflect (Store Lesson Memory)"]
    REF --> DEC["7. Decide (Score Nudge / Voice / Wait)"]
    DEC --> BUD["8. Budget & KillCheck (<2s STOP / /kill)"]
```

## Implemented in M0
- **Database (`jarvis_bridge.core.db`):** SQLite WAL database initialized from `SCHEMA.sql` with all 8 tables (`goals`, `tasks`, `memories`, `events`, `nudges`, `runs`, `approvals`, `audit`).
- **Audit (`jarvis_bridge.core.audit`):** Thread-safe append-only JSONL + SQLite audit log with `redact_value` / `redact_string`.
- **Kill Switch (`jarvis_bridge.core.kill_switch`):** 100ms `STOP` sentinel watcher + `threading.Event` interruptible wait + `POST /kill` / `POST /kill/reset`.
- **HTTP Endpoints (`jarvis_bridge.app`):** `GET /health`, `GET /status`, `POST /kill`, `POST /kill/reset` alongside existing `/healthz`, `/readyz`, `/approvals`, `/mcp`.
