# JarvisBridge — upgrade layer for Jarvis

**Download Jarvis first, then add JarvisBridge on top.** This repo does not replace Jarvis — it is the separate upgrade/connect layer (MCP bridge + “Jarvis Core” autonomy) that extends the desktop app built by EricTechPro.

- **Main Jarvis (app to download):** [EricTechPro/jarvis](https://github.com/EricTechPro/jarvis) — “Talk to your computer like Jarvis. It sees your screen, points, draws, clicks and calls tools, all grounded in your second brain.”
- **This repo (the upgrade):** [JishnuKarthikKonne/JarvisBridge](https://github.com/JishnuKarthikKonne/JarvisBridge) — connects that Jarvis to Gmail, Outlook, WhatsApp, files and screen, and adds its own memory/goals/approvals/briefs/scheduler core.

```text
1) Get Jarvis .......... https://github.com/EricTechPro/jarvis  (follow its README to download/install)
2) Clone this upgrade .. git clone https://github.com/JishnuKarthikKonne/JarvisBridge.git
3) Connect them ........ Jarvis → Abilities → Connections → Connect an App (stdio command below)
```

The original Jarvis stays closed-source and untouched. JarvisBridge only talks to it through public surfaces (MCP stdio / loopback HTTP), so you keep Jarvis’s UI, animations and voice exactly as shipped, and gain the extra tools on top.

## What you get

### Bridge adapters (existing JarvisBridge)
- **Gmail** (`gmail.*`): search/list/read + approval-gated drafts (uses the official `gmail` CLI with `AGY_UNATTENDED=1`, or Credential Manager OAuth).
- **Outlook** (`outlook.*`): search/list/read + approval-gated drafts/sends/deletes (Microsoft Graph OAuth in Credential Manager).
- **WhatsApp** (`whatsapp.*`): status + approval-gated drafts only — no auto-send.
- **Files** (`files.*`): scoped list/search/read + approval-gated write/delete, restricted to the bridge workspace and any folders you explicitly approve.
- **Screen** (`screen.*`): read-only displays, foreground-window metadata, PNG capture.

### Jarvis Core autonomy layer (12 `core.*` tools)
- `core.memory` — memories with cosine + importance + recency ranking, SHA-256 dedupe, read-only import from Jarvis’s `memory.json`.
- `core.goals` / `core.loop` → `core.plan` — goals, tasks and an 8-step agent loop (Observe → Retrieve → Plan → Act → Verify → Reflect → Decide → Budget/KillCheck) with retry, replan and a 2-failure circuit breaker.
- `core.brief` — grounded morning briefs from your second brain (`_context`, `_research`, `projects`).
- `core.approvals` — every medium/high-risk action needs an exact `approval_id` + SHA-256 `payload_hash`; destructive tools hard-block without it.
- `core.kill` — global kill switch: `STOP` file, `POST /kill`, or the MCP tool; checked before every tool call (responds within ~2s).
- `core.status` — health/metrics surface (`/status`, `/healthz`, `/readyz`).
- Embeddings via Ollama with deterministic hashed fallback; LLM routing `ollama → openrouter → gemini` with 429 backoff/jitter and per-call caps.
- Scheduler + suggestion engine (threshold 0.75, 20-min rate limit, quiet hours, dedupe) and a truthful voice engine (`OmniVoice → Windows SAPI → log_only`).

**37 MCP tools total** (12 `core.*` + bridge adapters), exposed over stdio and loopback HTTP `http://127.0.0.1:8765/mcp`.

## Hard Boundaries
- **Zero Jarvis tampering:** never modifies, patches, reverse-engineers, or reads the Jarvis binaries/UI/animations in `AppData` or the Jarvis data folder (only the read-only `memory.json` import described above).
- **Scoped files:** bridge logs, captures and defaults stay inside this repo folder, plus only folders you explicitly approve in config.
- **Loopback only:** binds strictly to `127.0.0.1` / `localhost`.
- **Approval-gated mutations:** reads run immediately; writes/deletes/sends preview first and execute only after exact approval. Everything is written to a redacted audit log (`data/audit.jsonl` + SQLite).

## Install the upgrade (after Jarvis is installed)

```powershell
git clone https://github.com/JishnuKarthikKonne/JarvisBridge.git
cd JarvisBridge
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -U pip
.venv\Scripts\pip.exe install -e ".[dev]"
Copy-Item config.example.toml config.toml   # then edit locally — config.toml is git-ignored
.venv\Scripts\jarvis-bridge.exe health
```

> `.venv`, `data/`, `logs/`, `*.db`, `.env` and `config.toml` are git-ignored on purpose — clone fresh on each machine and recreate them from `config.example.toml`.

## Connect JarvisBridge to Jarvis

Run the helper — it verifies the MCP stdio server and writes local manifests inside this repo (`jarvis-connection.json`, `.mcp.json`):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-jarvis-connection.ps1
```

Then in **Jarvis → Abilities → Connections → Connect an App**, paste exactly what the helper prints (adjust the path to your clone):

```text
Name                : jarvisbridge
Transport           : stdio
Command             : C:\...\JarvisBridge\.venv\Scripts\jarvis-bridge.exe
Args                : ["mcp-stdio"]
Single-line command : C:\...\JarvisBridge\.venv\Scripts\jarvis-bridge.exe mcp-stdio
```

Full walkthrough: [`docs/connections-entry.md`](docs/connections-entry.md) · MCP/approval details: [`docs/mcp-setup.md`](docs/mcp-setup.md) · Autostart: [`docs/autostart.md`](docs/autostart.md) · Troubleshooting: [`docs/troubleshooting.md`](docs/troubleshooting.md), [`docs/audio-wakeword-troubleshooting.md`](docs/audio-wakeword-troubleshooting.md).

## Run & verify

```powershell
.venv\Scripts\jarvis-bridge.exe serve          # loopback service on 127.0.0.1:8765
.venv\Scripts\jarvis-bridge.exe health          # readiness check for all adapters
.venv\Scripts\bridge-diag.exe audio --events --watch 10
.venv\Scripts\bridge-diag.exe hotkeys
.venv\Scripts\pytest.exe -v
.venv\Scripts\ruff.exe check src tests
```

Endpoints: `GET /healthz`, `GET /readyz`, `GET /status`, streamable HTTP MCP at `/mcp`, approvals at `/approvals` (`POST /approvals/{id}/approve|reject`), kill via `POST /kill` or a `STOP` file in the bridge root.

## Repo map

```text
src/jarvis_bridge/
  adapters/   gmail · outlook · whatsapp · files · screen
  core/       db · memory · brief · llm · loop · scheduler · suggestions · voice · kill_switch · approvals · audit
  security/   credentials + approval gate
  app.py · cli.py · mcp_server.py · health.py
tests/        adapter + core test suites (eval_core.py + test_*.py)
docs/         mcp-setup · connections-entry · autostart · troubleshooting
ARCHITECTURE.md · BUILD_REPORT.md · PROGRESS.md · RUNBOOK.md · DEMO.md · PROMPTS.md · SCHEMA.sql
config.example.toml
```

## Credits / provenance

- **Jarvis (main app):** [EricTechPro/jarvis](https://github.com/EricTechPro/jarvis) — download and install Jarvis from there first.
- **JarvisBridge (this upgrade):** built by Konne Jishnu Karthik ([JishnuKarthikKonne](https://github.com/JishnuKarthikKonne)) as a separate, non-invasive layer on top; it never modifies Jarvis itself.
