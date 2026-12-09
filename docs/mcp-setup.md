# JarvisBridge MCP Setup & Approval Workflow

## Running the Bridge Service (Loopback Only)

1. Check readiness for all adapters without starting the server:
   ```powershell
   jarvis-bridge health
   ```
2. Start the persistent local service bound strictly to `127.0.0.1:8765`:
   ```powershell
   jarvis-bridge serve
   ```
   - Liveness: `GET http://127.0.0.1:8765/healthz`
   - Readiness (lists `gmail`, `outlook`, `whatsapp`, `files`, `screen`): `GET http://127.0.0.1:8765/readyz`
   - Streamable HTTP MCP endpoint: `http://127.0.0.1:8765/mcp`
   - Approvals API: `GET /approvals`, `POST /approvals/{id}/approve`, `POST /approvals/{id}/reject`

3. Stdio MCP client command (e.g., for Jarvis Connections):
   - Command: `C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe`
   - Args: `["mcp-stdio"]`

## Exposed MCP Tools

- **Bridge:** `bridge.health` (`READ`)
- **Gmail:** `gmail.search`, `gmail.list`, `gmail.read`, `gmail.drafts.list` (`READ`); `gmail.draft.create` (`MUTATE_LOW` preview-only unless approved); `gmail.send`, `gmail.delete` (`HIGH_RISK` blocked until approved; live disabled)
- **Outlook:** `outlook.search`, `outlook.list`, `outlook.read` (`READ`); `outlook.draft.create` (`MUTATE_LOW` preview-only unless approved); `outlook.send`, `outlook.delete` (`HIGH_RISK` blocked until approved)
- **WhatsApp (skeleton):** `whatsapp.status` (`READ`); `whatsapp.draft.create` (`MUTATE_LOW` preview-only unless approved); `whatsapp.send` (`HIGH_RISK` blocked; no auto-send)
- **Files (scoped):** `files.list`, `files.search`, `files.read` (`READ`); `files.write` (`MUTATE_LOW` preview-only unless approved); `files.delete` (`HIGH_RISK` blocked until approved). Never accesses `C:\Users\jishn\Jarvis`, AppData Jarvis, or system folders.
- **Screen (read-only):** `screen.displays`, `screen.active_window`, `screen.capture` (`READ`)
