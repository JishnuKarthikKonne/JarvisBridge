# Hands-Free Open-Mic / Wake-Word ("Hey Jarvis") Troubleshooting & Bridge Mitigations

This guide documents **Windows OS-level causes** of unresponsive hands-free open-mic / wake-word detection and **bridge-side / OS-level mitigations** without modifying Jarvis.

## 1. Likely OS-Level Causes

1. **WASAPI Exclusive-Mode Contention (`AUDCLNT_E_DEVICE_IN_USE` / `MMSYSERR_ALLOCATED`)**
   - Conferencing apps, games, DAWs, or browser tabs can claim exclusive control of a capture endpoint when *"Allow applications to take exclusive control of this device"* is enabled.
   - When Jarvis closes and re-opens the mic stream (auto-listen re-open), stream initialization silently fails or stalls while another app holds the endpoint.

2. **Default Device (`eConsole`) vs. Default Communications (`eCommunications`) Split**
   - Windows tracks separate default capture roles (`Role:0` Console vs. `Role:2` Communications).
   - Plugging in a headset, waking from sleep, or starting a call can move `eCommunications` to a different microphone (e.g., `Realtek Array` vs. `Razer BlackShark V2`), leaving wake-word listeners attached to a quiet or muted endpoint.

3. **Bluetooth Hands-Free (HFP/SCO) Profile Switching & Auto-Listen Re-Open Latency**
   - Bluetooth headsets switch between stereo playback (A2DP) and mono mic+audio (HFP) when the mic opens. Each open/close cycle can incur a 1–3 second renegotiation gap, clipping the first syllable of `"Hey Jarvis"` or stalling re-open loops.

4. **Windows Communications Ducking (`UserDuckingPreference`)**
   - When Windows detects a Communications-role stream (`0`=Mute, `1`=80% reduction, `2`=50% reduction), audio levels or TTS/mic transitions can briefly attenuate or trigger device re-enumeration.

5. **Microphone Privacy Consent Toggles & USB Selective Suspend**
   - Toggling Windows Microphone Privacy (`Allow` / `Deny`) or USB headset power-saving suspension drops active capture handles until re-opened.

## 2. How to Observe Without Touching Jarvis

Run the read-only **JarvisBridge Audio EVENTS Harness**:

```powershell
bridge-diag audio --events
# Or watch live transitions for 15 seconds while reproducing the stall:
bridge-diag audio --events --watch 15
# Machine-readable JSON:
bridge-diag audio --events --watch 10 --json
```

Tracked read-only signals:
- `device_drift` / `default_device_changed` / `default_comms_changed`
- `wasapi_exclusive_lock` / `wasapi_exclusive_lock_risk` (checks endpoint exclusive-mode policy, non-Jarvis open mic sessions, and non-destructive 16 kHz mono `WAVE_FORMAT_QUERY`)
- `mic_privacy_toggled` / `mic_privacy_blocked`
- `communications_ducking_active`
- `auto_listen_reopen_risk`
- `audiosrv_state_changed`

## 3. Recommended OS & Bridge-Side Mitigations

- **Disable Exclusive Mode on Primary Mic:** *Windows Sound Settings -> More sound settings -> Recording -> [Primary Mic] -> Properties -> Advanced -> uncheck "Allow applications to take exclusive control of this device"*.
- **Unify Console & Communications Defaults:** Set the exact same wired/primary microphone as both **Default Device** and **Default Communications Device**.
- **Set Communications Ducking to "Do nothing":** *Sound Control Panel -> Communications -> Do nothing* (`UserDuckingPreference = 3`).
- **Avoid HFP Re-Open Loops:** For always-on wake-word, prefer a dedicated wired USB/3.5 mm or built-in mic array for input rather than a Bluetooth HFP profile.
- **Bridge Health Integration:** Poll `bridge.health` / `/readyz` and `bridge-diag audio --events` before assuming a voice failure is an app bug—JarvisBridge surfaces OS-level audio contention cleanly without touching Jarvis.
