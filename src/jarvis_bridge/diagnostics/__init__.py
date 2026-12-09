"""Read-only OS diagnostic harnesses for JarvisBridge (Phase 0)."""

from jarvis_bridge.diagnostics.audio import (
    AudioDiagnosticReport,
    AudioEvent,
    AudioEventsReport,
    AudioSnapshot,
    WatchAnalysis,
    analyze_watch_samples,
    run_audio_diagnostics,
    run_audio_events_harness,
)
from jarvis_bridge.diagnostics.hotkeys import HotkeyDiagnosticReport, run_hotkey_diagnostics

__all__ = [
    "AudioDiagnosticReport",
    "AudioEvent",
    "AudioEventsReport",
    "AudioSnapshot",
    "HotkeyDiagnosticReport",
    "WatchAnalysis",
    "analyze_watch_samples",
    "run_audio_diagnostics",
    "run_audio_events_harness",
    "run_hotkey_diagnostics",
]
