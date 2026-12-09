# Jarvis Core Runbook

## 1. Service Boundaries & Ports
- **Project Root:** `C:\Users\jishn\Projects\JarvisBridge`
- **Virtualenv:** `C:\Users\jishn\Projects\JarvisBridge\.venv` (Python 3.12)
- **Loopback Address:** `127.0.0.1:8765` (never exposed on `0.0.0.0`)
- **Read-Only External Roots:** `C:\Users\jishn\Jarvis\Data` (read-only metadata import), `C:\Users\jishn\OneDrive\Documents\Pictures\Desktop\jishn OS` (read-only unless `mirror_brief_to_second_brain = true`).
- **Jarvis Install:** `C:\Users\jishn\AppData\Local\Jarvis` is NEVER touched.

---

## 2. Start / Validate / Stop

### Validate on Ephemeral Port (`127.0.0.1:8766`)
If an older `jarvis-bridge` instance is running on `8765`, validate without interrupting it:
```powershell
cd C:\Users\jishn\Projects\JarvisBridge
.\.venv\Scripts\python.exe -m uvicorn jarvis_bridge.app:create_app --factory --host 127.0.0.1 --port 8766
```
Probe health and status:
```powershell
Invoke-RestMethod http://127.0.0.1:8766/health
Invoke-RestMethod http://127.0.0.1:8766/status
```

### Restart Production Service on `127.0.0.1:8765`
1. Find the process holding `8765`:
   ```powershell
   Get-NetTCPConnection -LocalPort 8765 -State Listen | Select-Object OwningProcess
   ```
2. Stop the old PID (`Stop-Process -Id <PID>`) when ready, then start the updated service:
   ```powershell
   Start-Process -FilePath 'C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe' `
     -ArgumentList 'serve' `
     -WorkingDirectory 'C:\Users\jishn\Projects\JarvisBridge' `
     -WindowStyle Hidden
   ```
3. Verify `/health`, `/readyz`, and `/status`:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:8765/health
   Invoke-RestMethod http://127.0.0.1:8765/status
   ```

---

## 3. Global Kill Switch (`< 2s` Halt)
Trigger immediately via **any** of:
1. HTTP endpoint:
   ```powershell
   Invoke-RestMethod -Method Post http://127.0.0.1:8765/kill
   ```
2. MCP tool: `core.kill`
3. Sentinel file:
   ```powershell
   New-Item -ItemType File -Path 'C:\Users\jishn\Projects\JarvisBridge\STOP' -Force
   # OR
   New-Item -ItemType File -Path 'C:\Users\jishn\JarvisCore\STOP' -Force
   ```

To resume after a kill:
1. Delete any `STOP` sentinel files (`Remove-Item` if present).
2. Reset via HTTP:
   ```powershell
   Invoke-RestMethod -Method Post http://127.0.0.1:8765/kill/reset
   ```

---

## 4. Windows Task Scheduler Autostart (Snippet Only — Run Manually If Desired)
```powershell
$action = New-ScheduledTaskAction `
  -Execute 'C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe' `
  -Argument 'serve' `
  -WorkingDirectory 'C:\Users\jishn\Projects\JarvisBridge'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
Register-ScheduledTask `
  -TaskName 'JarvisCoreLoopback' `
  -Action $action `
  -Trigger $trigger `
  -Settings $settings `
  -Description 'Jarvis Core + JarvisBridge loopback service (127.0.0.1:8765)'
```
To remove later:
```powershell
Unregister-ScheduledTask -TaskName 'JarvisCoreLoopback' -Confirm:$false
```

---

## 5. Rollback Procedure
1. Trigger `POST /kill` and stop the service process.
2. Back up `data\core.db`, `data\scheduler.db`, and `data\audit.jsonl`.
3. Inspect commits and revert to a prior milestone (`git log --oneline`):
   ```powershell
   cd C:\Users\jishn\Projects\JarvisBridge
   git checkout <commit-hash>
   ```
4. Re-run `.\.venv\Scripts\pytest.exe -q` before restarting.

---

## 6. Troubleshooting
- **Ollama offline (`provider_health.ollama == "offline"`):** Start Ollama (`ollama serve`) or ensure `OPENROUTER_API_KEY` / `GEMINI_API_KEY` environment variables are set. Embeddings automatically fall back to deterministic local BoW vectors when Ollama is unreachable.
- **429 Rate Limits:** `LlmClient` applies bounded exponential backoff + jitter and automatically moves down `ollama -> openrouter -> gemini`. Check `GET /status` (`provider_health` and `last_error`).
- **Voice TTS:** `VoiceEngine` tries `VoiceStudio/OmniVoice` (`http://127.0.0.1:8780/speak`) -> Windows `System.Speech` SAPI -> `log_only`. It only reports `spoken: true` if audio synthesis returned exit/status success.
