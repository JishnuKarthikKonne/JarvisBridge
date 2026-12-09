"""Tests for read-only audio and hotkey diagnostic harnesses."""

from __future__ import annotations

from jarvis_bridge.diagnostics.audio import (
    AudioDiagnosticReport,
    AudioSnapshot,
    CaptureDeviceInfo,
    EndpointPolicyInfo,
    analyze_watch_samples,
    diff_audio_snapshots,
    evaluate_audio_findings,
    evaluate_baseline_audio_events,
    run_audio_diagnostics,
    run_audio_events_harness,
)
from jarvis_bridge.diagnostics.hotkeys import (
    ForegroundWindowInfo,
    HotkeyDiagnosticReport,
    HotkeyProbeResult,
    decode_layout_toggle,
    evaluate_hotkey_findings,
    is_sticky_keys_enabled,
    run_hotkey_diagnostics,
)


def test_audio_findings_detect_missing_devices_and_deny_consent() -> None:
    report = AudioDiagnosticReport(
        timestamp_utc="2026-12-09T00:00:00+00:00",
        platform="win32",
        capture_devices=[],
        mic_consent_user="Allow",
        mic_consent_non_packaged="Deny",
        mic_consent_machine="Allow",
        audiosrv_state="stopped",
    )
    evaluate_audio_findings(report)
    joined = " ".join(report.findings)
    assert "No active Windows audio capture" in joined
    assert "Deny" in joined
    assert "stopped" in joined


def test_audio_findings_flag_bluetooth_hfp() -> None:
    report = AudioDiagnosticReport(
        timestamp_utc="2026-12-09T00:00:00+00:00",
        platform="win32",
        capture_devices=[
            CaptureDeviceInfo(
                device_id=0,
                name="Headset (Hands-Free AG Audio)",
                channels=1,
                bluetooth_suspected=True,
            )
        ],
        mic_consent_user="Allow",
        mic_consent_non_packaged="Allow",
        mic_consent_machine="Allow",
        audiosrv_state="running",
    )
    evaluate_audio_findings(report)
    assert any("Bluetooth" in item for item in report.findings)


def test_hotkey_findings_detect_ctrl_shift_toggle_and_collision() -> None:
    code, meaning = decode_layout_toggle("2")
    assert code == "2"
    assert "Ctrl + Shift" in meaning
    assert is_sticky_keys_enabled("511") is True
    assert is_sticky_keys_enabled("510") is False

    report = HotkeyDiagnosticReport(
        timestamp_utc="2026-12-09T00:00:00+00:00",
        platform="win32",
        layout_hotkey_code="2",
        layout_hotkey_meaning=meaning,
        language_hotkey_code="2",
        sticky_keys_flags="511",
        sticky_keys_enabled=True,
        foreground_window=ForegroundWindowInfo(process_name="Taskmgr.exe", pid=100, elevated=True),
        hotkey_probes=[
            HotkeyProbeResult(
                shortcut="Ctrl+Shift+S",
                status="already_registered_by_another_app",
                win32_error=1409,
            )
        ],
    )
    evaluate_hotkey_findings(report)
    joined = " ".join(report.findings)
    assert "Ctrl+Shift" in joined
    assert "StickyKeys" in joined
    assert "Ctrl+Shift+S" in joined
    assert "elevated" in joined


def test_live_readonly_diagnostics_smoke() -> None:
    audio_report = run_audio_diagnostics()
    assert audio_report.platform
    assert len(audio_report.findings) >= 1

    events_report = run_audio_events_harness(watch_seconds=0.25, interval_s=0.1)
    assert events_report.samples_collected >= 2
    assert events_report.baseline.platform
    assert events_report.watch_analysis is not None
    assert events_report.watch_analysis.reopen_latency_max_ms >= 0.0

    hotkey_report = run_hotkey_diagnostics(probe_hotkeys=False)
    assert hotkey_report.platform
    assert len(hotkey_report.findings) >= 1


def test_audio_events_harness_detects_drift_locks_and_privacy_toggles() -> None:
    snap1 = AudioSnapshot(
        timestamp_utc="2026-12-09T10:00:00+00:00",
        platform="win32",
        capture_devices=[
            CaptureDeviceInfo(0, "USB Mic", 2, False),
            CaptureDeviceInfo(1, "Headset (Hands-Free AG Audio)", 1, True),
        ],
        endpoints=[
            EndpointPolicyInfo("{ep-1}", "USB Mic", 1, True, True),
            EndpointPolicyInfo("{ep-2}", "Array Mic", 1, True, False),
        ],
        default_console_endpoint="USB Mic",
        default_comms_endpoint="Array Mic",
        mic_consent_user="Allow",
        mic_consent_non_packaged="Allow",
        mic_consent_machine="Allow",
        active_other_mic_sessions=1,
        ducking_preference=1,
        audiosrv_state="running",
        reopen_probe_status="allocated_exclusive_conflict",
    )
    baseline_events = evaluate_baseline_audio_events(snap1)
    baseline_types = {e.event_type for e in baseline_events}
    assert {
        "auto_listen_reopen_risk",
        "default_comms_split",
        "wasapi_exclusive_lock_risk",
        "wasapi_exclusive_lock",
        "communications_ducking_active",
    }.issubset(baseline_types)

    snap2 = AudioSnapshot(
        timestamp_utc="2026-12-09T10:00:01+00:00",
        platform="win32",
        capture_devices=[CaptureDeviceInfo(0, "USB Mic", 2, False)],
        endpoints=[EndpointPolicyInfo("{ep-1}", "USB Mic", 1, True, True)],
        default_console_endpoint="Array Mic",
        default_comms_endpoint="USB Mic",
        mic_consent_user="Deny",
        mic_consent_non_packaged="Allow",
        mic_consent_machine="Allow",
        active_other_mic_sessions=0,
        ducking_preference=3,
        audiosrv_state="stopped",
        reopen_probe_status="ok_16khz_mono_query",
    )
    diffs = diff_audio_snapshots(snap1, snap2)
    diff_types = {e.event_type for e in diffs}
    assert {
        "device_drift",
        "default_device_changed",
        "default_comms_changed",
        "mic_privacy_toggled",
        "mic_session_contention_changed",
        "ducking_preference_changed",
        "audiosrv_state_changed",
        "auto_listen_reopen_status_changed",
    }.issubset(diff_types)

    analysis = analyze_watch_samples([snap1, snap2], baseline_events + diffs)
    assert analysis.samples_collected == 2
    assert analysis.device_drift_count >= 1
    assert analysis.wasapi_lock_events >= 1
    assert analysis.mic_privacy_events >= 1
    assert analysis.reopen_stall_count == 1
    assert len(analysis.likely_causes) >= 3
