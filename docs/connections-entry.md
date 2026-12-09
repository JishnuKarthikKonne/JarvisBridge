# Connecting JarvisBridge in Jarvis (Screenshot-Free Guide)

JarvisBridge connects strictly through Jarvis's supported public **MCP stdio** connection surface. Nothing in `C:\Users\jishn\Jarvis` is edited or read by JarvisBridge.

---

## 1. Exact Connection Details

- **Name:** `jarvisbridge`
- **Transport:** `stdio`
- **Command:** `C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe`
- **Args:** `["mcp-stdio"]`
- **Single-line command (if Jarvis prompts for one command string):**
  ```text
  C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe mcp-stdio
  ```

---

## 2. One-Click Local Verification & Manifest Helper

Run inside `C:\Users\jishn\Projects\JarvisBridge`:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-jarvis-connection.ps1
```

Optional: add `-CopyCommand` to copy the single-line command directly to your Windows clipboard.

What the script does (inside `JarvisBridge` only):
1. Runs `jarvis-bridge.exe verify-stdio` to verify the live MCP `initialize`, `tools/list`, and `bridge.health` handshake over `stdio`.
2. Writes/refreshes `jarvis-connection.json` and `.mcp.json` inside `C:\Users\jishn\Projects\JarvisBridge`.
3. Prints the exact entry fields to paste into Jarvis.

---

## 3. Steps in Jarvis UI (Screenshot-Free)

1. Open Jarvis and navigate to **Abilities > Connections > Connect an App**.
2. Choose **Custom MCP / Stdio** (or the command-based MCP app option).
3. Enter the **Name**: `jarvisbridge`.
4. Paste the **Command**:
   - If separate Command + Args fields are shown:
     - Command: `C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe`
     - Args: `mcp-stdio` (or `["mcp-stdio"]` if JSON array)
   - If a single command line field is shown:
     - `C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe mcp-stdio`
5. Save/Connect the app, then ask Jarvis to call `bridge.health`.
   - You will see a single `jarvisbridge` MCP server exposing all 25 tools (`bridge.health`, `gmail.*`, `outlook.*`, `whatsapp.*`, `files.*`, `screen.*`) and all 5 adapters in `readiness.adapters`.

See [autostart.md](file:///C:/Users/jishn/Projects/JarvisBridge/docs/autostart.md) if you also want the `127.0.0.1:8765` loopback HTTP service (`serve`) to start automatically at logon.

---

## 4. Safety Guarantees

- **Read/Search (`READ`):** Executes immediately (`gmail.search`, `gmail.read`, `outlook.search`, `files.read`, `screen.displays`, `bridge.health`).
- **Drafts/Writes (`MUTATE_LOW`):** Returns a preview + `approval_id` + `payload_hash` by default; only writes/creates after explicit approval.
- **Send/Delete (`HIGH_RISK`):** Blocked until you approve that exact `approval_id` and `payload_hash`.
