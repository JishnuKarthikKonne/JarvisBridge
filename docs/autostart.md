# JarvisBridge Loopback Service & Autostart Guide

JarvisBridge runs as an independent local loopback service bound strictly to `127.0.0.1:8765` (never modifying Jarvis).

## 1. Start / Probe Manually

Start detached in the background:
```powershell
Start-Process -FilePath 'C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe' `
  -ArgumentList 'serve' `
  -WorkingDirectory 'C:\Users\jishn\Projects\JarvisBridge' `
  -WindowStyle Hidden
```

Verify liveness and readiness:
```powershell
Invoke-RestMethod http://127.0.0.1:8765/healthz
Invoke-RestMethod http://127.0.0.1:8765/readyz
```

## 2. Optional Windows Autostart (At Logon)

If you want `jarvis-bridge serve` to start automatically when you sign in to Windows, register a user-level Scheduled Task (no admin required):

```powershell
$action = New-ScheduledTaskAction `
  -Execute 'C:\Users\jishn\Projects\JarvisBridge\.venv\Scripts\jarvis-bridge.exe' `
  -Argument 'serve' `
  -WorkingDirectory 'C:\Users\jishn\Projects\JarvisBridge'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
Register-ScheduledTask -TaskName 'JarvisBridgeLoopback' -Action $action -Trigger $trigger -Settings $settings -Description 'Local 127.0.0.1 MCP bridge service'
```

To check or remove the scheduled task later:
```powershell
Get-ScheduledTask -TaskName 'JarvisBridgeLoopback'
Unregister-ScheduledTask -TaskName 'JarvisBridgeLoopback' -Confirm:$false
```

> Note: Jarvis Connections (`mcp-stdio`) spawns `jarvis-bridge.exe mcp-stdio` on demand, so autostart is only needed when you also want the persistent `http://127.0.0.1:8765` `/healthz`, `/readyz`, `/approvals`, and `/mcp` endpoints always listening.
