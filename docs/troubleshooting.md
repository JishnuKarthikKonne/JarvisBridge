# JarvisBridge Troubleshooting Guide

All diagnostics and mitigations below run strictly inside `JarvisBridge` or against public Windows OS surfaces—never touching `C:\Users\jishn\Jarvis`, Jarvis binaries, data, or UI/animations.

---

## 1. Service & Adapter Readiness (`/healthz` & `/readyz`)

Run `jarvis-bridge health` (or `GET http://127.0.0.1:8765/readyz`):
- `adapters` lists all enabled adapters: `gmail`, `outlook`, `whatsapp`, `files`, `screen`.
- `status = "unconfigured"` (`configured = false`): adapter is loaded cleanly, waiting for its OAuth/API secret in Windows Credential Manager (`JarvisBridge/<adapter>:<account>`).
- `status = "circuit_open"`: repeated transient upstream failures tripped the circuit breaker; wait `recovery_timeout_s` (default 30s) or verify network connectivity.

## 2. Error Code Reference

| Error Code | Meaning | Action |
|---|---|---|
| `AUTH_MISSING` | No secret found in Windows Credential Manager (or standalone `gmail.exe` lacks `GCLI_ACCESS_TOKEN` outside Antigravity's plugin proxy) | Store token under `JarvisBridge/<adapter>:<account>` with `credentials.mode = "windows_vault"` |
| `AUTH_EXPIRED` | Upstream returned HTTP 401 | Refresh/re-store OAuth token in Windows Credential Manager |
| `APPROVAL_REQUIRED` | Missing, rejected, expired, or hash-mismatched `approval_id` | Approve exact ticket via `POST /approvals/{id}/approve` |
| `PATH_FORBIDDEN` | Path targets Jarvis, AppData Jarvis, system dirs, or outside approved roots | Use paths inside `JarvisBridge\workspace` or `user_approved_roots` |
| `PHASE_CAP_BLOCKED` | Action intentionally disabled (e.g., WhatsApp live auto-send) | Use draft preview/create instead |
| `RATE_LIMITED` / `UPSTREAM_TIMEOUT` | Transient upstream throttle/timeout (auto-retried with backoff) | Retry after cooldown or inspect `logs/bridge.jsonl` |
| `CIRCUIT_OPEN` | Circuit breaker tripped after repeated transport errors | Wait `recovery_timeout_s` and re-check `/readyz` |

## 3. Shortcut & Hotkey Unreliability (`Ctrl+Shift`, `Ctrl+Shift+S`, `Ctrl+Shift+A`)

Run `bridge-diag hotkeys`:
- **`win32_error=1409` (`already_registered_by_another_app`):** Another running app (Edge/Chrome Web Capture, Teams, PowerToys, NVIDIA overlay, OneNote) already holds `Ctrl+Shift+S` or `Ctrl+Shift+A` via `RegisterHotKey`. Disable the conflicting app's shortcut.
- **`Layout Toggle: code=2` (or `unset` locale default):** Windows intercepts `Ctrl+Shift` taps to switch keyboard layouts. Set *Advanced keyboard settings -> Input language hot keys -> Between input languages* to `(None)`.
- **`Foreground Window elevated=True`:** Windows UIPI blocks non-elevated keyboard hooks whenever an elevated/Admin window has focus.

## 4. Open-Mic & "Hey Jarvis" Wake-Word Unresponsiveness

Run a live capture during a wake-word repro (10–15 seconds):
```powershell
bridge-diag audio --events --watch 15
```

What the `--watch` analysis inspects:
1. **Device drift (`device_drift`, `default_device_changed`, `default_comms_changed`):** Input endpoint disconnects/re-enumerates or `eConsole` vs `eCommunications` diverges.
2. **WASAPI exclusive lock (`wasapi_exclusive_lock`, `wasapi_exclusive_lock_risk`):** Endpoint allows exclusive mode while another desktop app holds an active mic session, or `WAVE_FORMAT_QUERY` returns `MMSYSERR_ALLOCATED`.
3. **Mic privacy toggles (`mic_privacy_blocked`, `mic_privacy_toggled`):** Windows Microphone Consent (`User` / `NonPackaged` / `Machine`) flips to `Deny`.
4. **Auto-listen re-open timing (`reopen_latency_min/avg/max_ms`, `reopen_stall_count`):** Measures 16 kHz mono capture re-open probe latency across every watch sample to catch Bluetooth HFP/SCO renegotiation stalls or driver delays.

### Bridge-Side & OS Mitigations
- Uncheck **Allow applications to take exclusive control of this device** on your primary mic (*Sound Control Panel -> Recording -> Properties -> Advanced*).
- Set the same primary microphone as both **Default Device** and **Default Communications Device**.
- Set *Sound Control Panel -> Communications* to **Do nothing** (`UserDuckingPreference = 3`).
- Prefer a wired/built-in mic over Bluetooth HFP for always-on wake-word capture to avoid 1–3s HFP profile re-open stalls.
