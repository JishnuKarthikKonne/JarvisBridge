# JarvisBridge

A standalone local bridge application connecting Jarvis to external apps through supported public surfaces (MCP servers, documented APIs, and read-only OS surfaces) without ever modifying, reading into, or patching Jarvis.

## Hard Boundaries
- **Zero Jarvis tampering:** Never modifies, patches, reverse-engineers, or reads `C:\Users\jishn\Jarvis`, AppData Jarvis directories, or Jarvis binaries/UI/animations.
- **Scoped files:** Bridge logs, captures, and default files stay inside `C:\Users\jishn\Projects\JarvisBridge` (plus explicit `user_approved_roots` only).
- **Loopback-only service:** Binds strictly to `127.0.0.1` / `localhost`.
- **Per-action approval gate:** `READ` allowed, `MUTATE_LOW` preview-only until approved, `HIGH_RISK` (send/delete) blocked until exact `approval_id` + `payload_hash` approval.

## Implemented Adapters
- **Gmail** (`gmail.*`): read/search/list + approval-gated drafts (uses existing official `gmail` CLI with `AGY_UNATTENDED=1` or Credential Manager OAuth)
- **Outlook** (`outlook.*`): read/search/list + approval-gated drafts/send/delete (Microsoft Graph OAuth in Credential Manager)
- **WhatsApp** (`whatsapp.*`): draft-only skeleton (status + approval-gated drafts; no auto-send)
- **Files** (`files.*`): scoped read/search/list + approval-gated write/delete
- **Screen** (`screen.*`): read-only displays, foreground window metadata, and PNG capture

## Quick Start
```powershell
.venv\Scripts\pytest.exe -v
.venv\Scripts\ruff.exe check src tests
.venv\Scripts\jarvis-bridge.exe health
.venv\Scripts\bridge-diag.exe audio --events --watch 10
.venv\Scripts\bridge-diag.exe hotkeys
```
