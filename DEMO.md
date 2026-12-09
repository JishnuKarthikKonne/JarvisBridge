# Jarvis Core Demo Script

Run against a live loopback instance on `http://127.0.0.1:8766` (or `8765` after restarting production):

## 1. Start Ephemeral Server
```powershell
cd C:\Users\jishn\Projects\JarvisBridge
.\.venv\Scripts\python.exe -m uvicorn jarvis_bridge.app:create_app --factory --host 127.0.0.1 --port 8766
```

## 2. Health, Status, and Morning Brief
```powershell
$base = "http://127.0.0.1:8766"
Invoke-RestMethod "$base/health"
Invoke-RestMethod "$base/status" | ConvertTo-Json -Depth 4
Invoke-RestMethod "$base/brief" | ConvertTo-Json -Depth 4
```
Expected: `GET /health` returns `status=ok`, `GET /brief` returns 5 grounded bullets citing sources (`calendar`, `urgent_mail`, `tasks`, `opportunity`, `question`) and writes `data\briefs\brief-YYYY-MM-DD.md`.

## 3. Memory Round-Trip
```powershell
Invoke-RestMethod -Method Post "$base/core/remember" -ContentType "application/json" `
  -Body '{"text":"VLSI Unit 1 covers stuck-at fault models and ATPG.","kind":"fact","importance":0.9}'
Invoke-RestMethod -Method Post "$base/core/recall" -ContentType "application/json" `
  -Body '{"query":"stuck-at fault ATPG","k":3}'
```

## 4. Goal Creation & Autonomous Run
```powershell
$goal = Invoke-RestMethod -Method Post "$base/core/goal" -ContentType "application/json" `
  -Body '{"title":"Prepare for my VLSI Unit 1 test","priority":1}'
Invoke-RestMethod "$base/core/goals"
Invoke-RestMethod -Method Post "$base/core/run" -ContentType "application/json" `
  -Body (@{goal="Prepare for my VLSI Unit 1 test"; goal_id=$goal.id} | ConvertTo-Json)
```

## 5. Simulated VIP Email -> Proactive Nudge
```powershell
Invoke-RestMethod -Method Post "$base/core/events" -ContentType "application/json" `
  -Body '{"source":"gmail","event_type":"vip_email","payload":{"from":"prof@uni.edu","subject":"URGENT: VLSI Unit 1 syllabus update"},"speak":false}'
Invoke-RestMethod "$base/core/nudges"
```

## 6. MCP Tools Handshake (37 Tools = 25 Bridge + 12 Core)
```powershell
.\.venv\Scripts\jarvis-bridge.exe verify-stdio
```

## 7. Kill Switch (`< 2s`) & Audit Evidence
```powershell
Invoke-RestMethod -Method Post "$base/kill"
Invoke-RestMethod "$base/health"
Get-Content .\data\audit.jsonl -Tail 10
Invoke-RestMethod -Method Post "$base/kill/reset"
```

## 8. Run Full Verification & Eval Harness
```powershell
.\.venv\Scripts\pytest.exe -v
.\.venv\Scripts\python.exe tests\eval_core.py
.\.venv\Scripts\ruff.exe check src tests
```
