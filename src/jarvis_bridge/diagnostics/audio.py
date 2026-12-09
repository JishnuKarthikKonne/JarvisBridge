"""Read-only Windows audio capture, privacy, exclusive-lock, and drift EVENTS harness."""

from __future__ import annotations

import ctypes
import struct
import sys
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]


_CONSENT_SUBKEY = (
    r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
)
_NON_PACKAGED_SUBKEY = _CONSENT_SUBKEY + r"\NonPackaged"
_MMDEVICES_CAPTURE_SUBKEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
_AUDIO_DUCKING_SUBKEY = r"Software\Microsoft\Multimedia\Audio"

_SC_MANAGER_CONNECT = 0x0001
_SERVICE_QUERY_STATUS = 0x0004
_SERVICE_RUNNING = 4

_DEVICE_STATE_ACTIVE = 1
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_QUERY = 0x0001
_WAVE_MAPPER = 0xFFFFFFFF

_DUCKING_LABELS = {
    0: "Mute all other sounds",
    1: "Reduce volume of other sounds by 80%",
    2: "Reduce volume of other sounds by 50%",
    3: "Do nothing",
}


class _WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
    ]


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _SERVICE_STATUS(ctypes.Structure):
    _fields_ = [
        ("dwServiceType", wintypes.DWORD),
        ("dwCurrentState", wintypes.DWORD),
        ("dwControlsAccepted", wintypes.DWORD),
        ("dwWin32ExitCode", wintypes.DWORD),
        ("dwServiceSpecificExitCode", wintypes.DWORD),
        ("dwCheckPoint", wintypes.DWORD),
        ("dwWaitHint", wintypes.DWORD),
    ]


@dataclass(frozen=True)
class CaptureDeviceInfo:
    """Read-only summary of a Windows waveIn capture device."""

    device_id: int
    name: str
    channels: int
    bluetooth_suspected: bool


@dataclass(frozen=True)
class EndpointPolicyInfo:
    """Read-only Windows MMDevice capture endpoint metadata and exclusive-mode flags."""

    endpoint_id: str
    friendly_name: str
    device_state: int
    exclusive_mode_allowed: bool | None
    exclusive_priority: bool | None
    role_console_ts: tuple[int, ...] | None = None
    role_comms_ts: tuple[int, ...] | None = None


@dataclass(frozen=True)
class AudioEvent:
    """Single observed state transition or baseline risk event."""

    timestamp_utc: str
    event_type: str
    severity: str
    detail: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AudioSnapshot:
    """Point-in-time read-only OS audio state used by the EVENTS harness."""

    timestamp_utc: str
    platform: str
    capture_devices: list[CaptureDeviceInfo] = field(default_factory=list)
    endpoints: list[EndpointPolicyInfo] = field(default_factory=list)
    default_wavein_device: str | None = None
    default_console_endpoint: str | None = None
    default_comms_endpoint: str | None = None
    mic_consent_user: str = "unset"
    mic_consent_non_packaged: str = "unset"
    mic_consent_machine: str = "unset"
    active_other_mic_sessions: int = 0
    ducking_preference: int | None = None
    audiosrv_state: str = "unknown"
    reopen_probe_status: str = "not_run"
    reopen_probe_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WatchAnalysis:
    """Aggregate timing and fault analysis across a live --watch capture window."""

    samples_collected: int
    device_drift_count: int
    wasapi_lock_events: int
    mic_privacy_events: int
    reopen_latency_min_ms: float
    reopen_latency_avg_ms: float
    reopen_latency_max_ms: float
    reopen_stall_count: int
    likely_causes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AudioDiagnosticReport:
    """Structured read-only audio diagnostic output."""

    timestamp_utc: str
    platform: str
    capture_devices: list[CaptureDeviceInfo] = field(default_factory=list)
    mic_consent_user: str = "unknown"
    mic_consent_non_packaged: str = "unknown"
    mic_consent_machine: str = "unknown"
    audiosrv_state: str = "unknown"
    findings: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AudioEventsReport:
    """Read-only audio EVENTS harness output."""

    started_utc: str
    completed_utc: str
    watch_seconds: float
    samples_collected: int
    baseline: AudioSnapshot
    latest: AudioSnapshot
    events: list[AudioEvent] = field(default_factory=list)
    watch_analysis: WatchAnalysis | None = None
    findings: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_reg_value(root: Any, subkey: str, value_name: str) -> Any:
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
            return value
    except OSError:
        return None


def _read_reg_str(root: Any, subkey: str, value_name: str) -> str | None:
    val = _read_reg_value(root, subkey, value_name)
    return str(val) if val is not None else None


def _decode_systemtime_tuple(raw: Any) -> tuple[int, ...] | None:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 16:
        return None
    # Windows SYSTEMTIME: 8 unsigned 16-bit ints (year, month, dow, day, hour, min, sec, ms)
    parts = struct.unpack("<8H", raw)
    # Reorder without day-of-week so lexicographical tuple comparison matches chronology.
    return (parts[0], parts[1], parts[3], parts[4], parts[5], parts[6], parts[7])


def _enumerate_wavein_devices() -> list[CaptureDeviceInfo]:
    if sys.platform != "win32":
        return []

    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    winmm.waveInGetNumDevs.argtypes = []
    winmm.waveInGetNumDevs.restype = wintypes.UINT
    winmm.waveInGetDevCapsW.argtypes = [wintypes.UINT, ctypes.POINTER(_WAVEINCAPSW), wintypes.UINT]
    winmm.waveInGetDevCapsW.restype = wintypes.UINT

    count = int(winmm.waveInGetNumDevs())
    devices: list[CaptureDeviceInfo] = []
    for idx in range(count):
        caps = _WAVEINCAPSW()
        rc = winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
        if rc == 0:
            name = caps.szPname.strip()
            lowered = name.lower()
            bt_hint = any(tok in lowered for tok in ("hands-free", "headset", "bluetooth", "hfp"))
            devices.append(
                CaptureDeviceInfo(
                    device_id=idx,
                    name=name,
                    channels=int(caps.wChannels),
                    bluetooth_suspected=bt_hint,
                )
            )
    return devices


def _query_pcm16k_reopen_probe() -> tuple[str, float]:
    """Non-destructive WAVE_FORMAT_QUERY check with latency measurement in ms."""
    if sys.platform != "win32":
        return "unsupported_platform", 0.0

    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    winmm.waveInOpen.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.UINT,
        ctypes.POINTER(_WAVEFORMATEX),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    winmm.waveInOpen.restype = wintypes.UINT

    fmt = _WAVEFORMATEX(
        wFormatTag=_WAVE_FORMAT_PCM,
        nChannels=1,
        nSamplesPerSec=16000,
        nAvgBytesPerSec=32000,
        nBlockAlign=2,
        wBitsPerSample=16,
        cbSize=0,
    )
    t0 = time.perf_counter()
    rc = int(winmm.waveInOpen(None, _WAVE_MAPPER, ctypes.byref(fmt), 0, 0, _WAVE_FORMAT_QUERY))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    if rc == 0:
        return "ok_16khz_mono_query", elapsed_ms
    if rc == 4:  # MMSYSERR_ALLOCATED
        return "allocated_exclusive_conflict", elapsed_ms
    if rc == 32:  # WAVERR_BADFORMAT
        return "format_unsupported", elapsed_ms
    return f"mmresult_{rc}", elapsed_ms


def _read_mmdevice_capture_endpoints() -> tuple[list[EndpointPolicyInfo], str | None, str | None]:
    if sys.platform != "win32" or winreg is None:
        return [], None, None

    endpoints: list[EndpointPolicyInfo] = []
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, _MMDEVICES_CAPTURE_SUBKEY, 0, winreg.KEY_READ
        ) as root_key:
            subkey_count, _, _ = winreg.QueryInfoKey(root_key)
            for idx in range(subkey_count):
                ep_id = winreg.EnumKey(root_key, idx)
                ep_subkey = f"{_MMDEVICES_CAPTURE_SUBKEY}\\{ep_id}"
                prop_subkey = f"{ep_subkey}\\Properties"
                state_raw = _read_reg_value(winreg.HKEY_LOCAL_MACHINE, ep_subkey, "DeviceState")
                state = int(state_raw) if isinstance(state_raw, int) else 0
                if state != _DEVICE_STATE_ACTIVE:
                    continue

                friendly = (
                    _read_reg_str(
                        winreg.HKEY_LOCAL_MACHINE,
                        prop_subkey,
                        "{a45c254e-df1c-4efd-8020-67d146a850e0},2",
                    )
                    or _read_reg_str(
                        winreg.HKEY_LOCAL_MACHINE,
                        prop_subkey,
                        "{b3f8fa53-0004-438e-9003-51a46e139bfc},6",
                    )
                    or ep_id
                )
                excl_allow_raw = _read_reg_value(
                    winreg.HKEY_LOCAL_MACHINE,
                    prop_subkey,
                    "{b3f8fa53-0004-438e-9003-51a46e139bfc},3",
                )
                excl_prio_raw = _read_reg_value(
                    winreg.HKEY_LOCAL_MACHINE,
                    prop_subkey,
                    "{b3f8fa53-0004-438e-9003-51a46e139bfc},4",
                )
                role0 = _decode_systemtime_tuple(
                    _read_reg_value(winreg.HKEY_LOCAL_MACHINE, ep_subkey, "Role:0")
                )
                role2 = _decode_systemtime_tuple(
                    _read_reg_value(winreg.HKEY_LOCAL_MACHINE, ep_subkey, "Role:2")
                )
                endpoints.append(
                    EndpointPolicyInfo(
                        endpoint_id=ep_id,
                        friendly_name=friendly,
                        device_state=state,
                        exclusive_mode_allowed=(
                            bool(excl_allow_raw) if isinstance(excl_allow_raw, int) else None
                        ),
                        exclusive_priority=(
                            bool(excl_prio_raw) if isinstance(excl_prio_raw, int) else None
                        ),
                        role_console_ts=role0,
                        role_comms_ts=role2,
                    )
                )
    except OSError:
        return [], None, None

    console_candidates = [e for e in endpoints if e.role_console_ts is not None]
    comms_candidates = [e for e in endpoints if e.role_comms_ts is not None]
    default_console = (
        max(console_candidates, key=lambda e: e.role_console_ts or ()).friendly_name
        if console_candidates
        else None
    )
    default_comms = (
        max(comms_candidates, key=lambda e: e.role_comms_ts or ()).friendly_name
        if comms_candidates
        else None
    )
    return endpoints, default_console, default_comms


def _count_other_active_mic_sessions() -> int:
    """Count non-Jarvis NonPackaged apps with an open mic session (LastUsedTimeStop == 0).

    Explicitly skips any subkey referencing Jarvis so Jarvis data is never read.
    """
    if sys.platform != "win32" or winreg is None:
        return 0
    active_count = 0
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _NON_PACKAGED_SUBKEY, 0, winreg.KEY_READ
        ) as key:
            sub_count, _, _ = winreg.QueryInfoKey(key)
            for idx in range(sub_count):
                sub_name = winreg.EnumKey(key, idx)
                if "jarvis" in sub_name.lower():
                    continue
                full_sub = f"{_NON_PACKAGED_SUBKEY}\\{sub_name}"
                start_raw = _read_reg_value(winreg.HKEY_CURRENT_USER, full_sub, "LastUsedTimeStart")
                stop_raw = _read_reg_value(winreg.HKEY_CURRENT_USER, full_sub, "LastUsedTimeStop")
                if isinstance(start_raw, int) and start_raw > 0 and stop_raw == 0:
                    active_count += 1
    except OSError:
        return 0
    return active_count


def _query_audiosrv_state() -> str:
    if sys.platform != "win32":
        return "unsupported_platform"

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    sc_handle = ctypes.c_void_p
    advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    advapi32.OpenSCManagerW.restype = sc_handle
    advapi32.OpenServiceW.argtypes = [sc_handle, wintypes.LPCWSTR, wintypes.DWORD]
    advapi32.OpenServiceW.restype = sc_handle
    advapi32.QueryServiceStatus.argtypes = [sc_handle, ctypes.POINTER(_SERVICE_STATUS)]
    advapi32.QueryServiceStatus.restype = wintypes.BOOL
    advapi32.CloseServiceHandle.argtypes = [sc_handle]
    advapi32.CloseServiceHandle.restype = wintypes.BOOL

    scm = advapi32.OpenSCManagerW(None, None, _SC_MANAGER_CONNECT)
    if not scm:
        return "unavailable"
    svc = None
    try:
        svc = advapi32.OpenServiceW(scm, "Audiosrv", _SERVICE_QUERY_STATUS)
        if not svc:
            return "not_found"
        status = _SERVICE_STATUS()
        if not advapi32.QueryServiceStatus(svc, ctypes.byref(status)):
            return "query_failed"
        state_map = {
            1: "stopped",
            2: "start_pending",
            3: "stop_pending",
            _SERVICE_RUNNING: "running",
            5: "continue_pending",
            6: "pause_pending",
            7: "paused",
        }
        return state_map.get(int(status.dwCurrentState), f"state_{status.dwCurrentState}")
    finally:
        if svc:
            advapi32.CloseServiceHandle(svc)
        advapi32.CloseServiceHandle(scm)


def collect_audio_snapshot() -> AudioSnapshot:
    """Collect a single read-only OS audio state snapshot."""
    now = datetime.now(tz=UTC).isoformat()
    if sys.platform != "win32" or winreg is None:
        return AudioSnapshot(
            timestamp_utc=now,
            platform=sys.platform,
            audiosrv_state="unsupported_platform",
            reopen_probe_status="unsupported_platform",
        )

    endpoints, def_console, def_comms = _read_mmdevice_capture_endpoints()
    devices = _enumerate_wavein_devices()
    duck_raw = _read_reg_value(winreg.HKEY_CURRENT_USER, _AUDIO_DUCKING_SUBKEY, "UserDuckingPreference")
    duck_val = int(duck_raw) if isinstance(duck_raw, int) else None
    probe_status, probe_ms = _query_pcm16k_reopen_probe()

    return AudioSnapshot(
        timestamp_utc=now,
        platform=sys.platform,
        capture_devices=devices,
        endpoints=endpoints,
        default_wavein_device=devices[0].name if devices else None,
        default_console_endpoint=def_console or (devices[0].name if devices else None),
        default_comms_endpoint=def_comms,
        mic_consent_user=_read_reg_str(winreg.HKEY_CURRENT_USER, _CONSENT_SUBKEY, "Value")
        or "unset",
        mic_consent_non_packaged=_read_reg_str(
            winreg.HKEY_CURRENT_USER, _NON_PACKAGED_SUBKEY, "Value"
        )
        or "unset",
        mic_consent_machine=_read_reg_str(winreg.HKEY_LOCAL_MACHINE, _CONSENT_SUBKEY, "Value")
        or "unset",
        active_other_mic_sessions=_count_other_active_mic_sessions(),
        ducking_preference=duck_val,
        audiosrv_state=_query_audiosrv_state(),
        reopen_probe_status=probe_status,
        reopen_probe_ms=probe_ms,
    )


def evaluate_baseline_audio_events(snapshot: AudioSnapshot) -> list[AudioEvent]:
    """Derive baseline OS-level risk events from a snapshot."""
    events: list[AudioEvent] = []
    ts = snapshot.timestamp_utc

    if not snapshot.capture_devices:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="device_drift",
                severity="critical",
                detail="No active Windows capture devices detected.",
            )
        )

    if any(dev.bluetooth_suspected for dev in snapshot.capture_devices):
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="auto_listen_reopen_risk",
                severity="warning",
                detail=(
                    "Bluetooth Hands-Free/Headset capture device detected; "
                    "A2DP<->HFP profile switching introduces 1-3s mic re-open latency."
                ),
            )
        )

    if (
        snapshot.default_console_endpoint
        and snapshot.default_comms_endpoint
        and snapshot.default_console_endpoint != snapshot.default_comms_endpoint
    ):
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="default_comms_split",
                severity="warning",
                detail=(
                    f"Default Console mic ('{snapshot.default_console_endpoint}') differs from "
                    f"Default Communications mic ('{snapshot.default_comms_endpoint}')."
                ),
                metadata={
                    "default_console": snapshot.default_console_endpoint,
                    "default_comms": snapshot.default_comms_endpoint,
                },
            )
        )

    excl_enabled_eps = [ep.friendly_name for ep in snapshot.endpoints if ep.exclusive_mode_allowed]
    if excl_enabled_eps and snapshot.active_other_mic_sessions > 0:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="wasapi_exclusive_lock_risk",
                severity="warning",
                detail=(
                    f"{snapshot.active_other_mic_sessions} other desktop app(s) currently hold "
                    "an open mic session while WASAPI exclusive mode is allowed on capture endpoints."
                ),
                metadata={"endpoints": excl_enabled_eps},
            )
        )

    if snapshot.reopen_probe_status == "allocated_exclusive_conflict":
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="wasapi_exclusive_lock",
                severity="critical",
                detail="16 kHz mono capture query returned MMSYSERR_ALLOCATED (device exclusively held).",
            )
        )

    for scope, value in (
        ("user", snapshot.mic_consent_user),
        ("non_packaged", snapshot.mic_consent_non_packaged),
        ("machine", snapshot.mic_consent_machine),
    ):
        if value.lower() == "deny":
            events.append(
                AudioEvent(
                    timestamp_utc=ts,
                    event_type="mic_privacy_blocked",
                    severity="critical",
                    detail=f"Windows microphone privacy ({scope}) is set to Deny.",
                )
            )

    if snapshot.ducking_preference in (0, 1, 2):
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="communications_ducking_active",
                severity="info",
                detail=(
                    f"Windows Communications ducking is '{_DUCKING_LABELS[snapshot.ducking_preference]}', "
                    "which can attenuate audio during comms-role transitions."
                ),
            )
        )

    if snapshot.audiosrv_state not in ("running", "unsupported_platform"):
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="audiosrv_not_running",
                severity="critical",
                detail=f"Windows Audio service (Audiosrv) state is '{snapshot.audiosrv_state}'.",
            )
        )

    return events


def diff_audio_snapshots(prev: AudioSnapshot, curr: AudioSnapshot) -> list[AudioEvent]:
    """Compare two AudioSnapshots and return discrete transition events."""
    events: list[AudioEvent] = []
    ts = curr.timestamp_utc

    prev_names = [d.name for d in prev.capture_devices]
    curr_names = [d.name for d in curr.capture_devices]
    if prev_names != curr_names:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="device_drift",
                severity="warning",
                detail=f"Capture device list changed: {prev_names} -> {curr_names}",
                metadata={"previous": prev_names, "current": curr_names},
            )
        )

    if prev.default_console_endpoint != curr.default_console_endpoint:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="default_device_changed",
                severity="warning",
                detail=(
                    f"Default Console mic drifted: "
                    f"{prev.default_console_endpoint} -> {curr.default_console_endpoint}"
                ),
            )
        )

    if prev.default_comms_endpoint != curr.default_comms_endpoint:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="default_comms_changed",
                severity="warning",
                detail=(
                    f"Default Communications mic drifted: "
                    f"{prev.default_comms_endpoint} -> {curr.default_comms_endpoint}"
                ),
            )
        )

    if (
        prev.mic_consent_user != curr.mic_consent_user
        or prev.mic_consent_non_packaged != curr.mic_consent_non_packaged
        or prev.mic_consent_machine != curr.mic_consent_machine
    ):
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="mic_privacy_toggled",
                severity="critical",
                detail=(
                    f"Mic consent changed: user={curr.mic_consent_user}, "
                    f"non_packaged={curr.mic_consent_non_packaged}, machine={curr.mic_consent_machine}"
                ),
            )
        )

    if prev.active_other_mic_sessions != curr.active_other_mic_sessions:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="mic_session_contention_changed",
                severity="info",
                detail=(
                    f"Active non-Jarvis desktop mic sessions changed: "
                    f"{prev.active_other_mic_sessions} -> {curr.active_other_mic_sessions}"
                ),
            )
        )

    if prev.ducking_preference != curr.ducking_preference:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="ducking_preference_changed",
                severity="info",
                detail=f"UserDuckingPreference changed: {prev.ducking_preference} -> {curr.ducking_preference}",
            )
        )

    if prev.audiosrv_state != curr.audiosrv_state:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="audiosrv_state_changed",
                severity="critical",
                detail=f"Audiosrv state changed: {prev.audiosrv_state} -> {curr.audiosrv_state}",
            )
        )

    if prev.reopen_probe_status != curr.reopen_probe_status:
        events.append(
            AudioEvent(
                timestamp_utc=ts,
                event_type="auto_listen_reopen_status_changed",
                severity="warning",
                detail=(
                    f"16kHz PCM stream re-open probe changed: "
                    f"{prev.reopen_probe_status} -> {curr.reopen_probe_status}"
                ),
            )
        )

    return events


def analyze_watch_samples(
    snapshots: list[AudioSnapshot],
    events: list[AudioEvent],
    *,
    stall_threshold_ms: float = 150.0,
) -> WatchAnalysis:
    """Summarize live --watch capture samples and diagnose wake-word/re-open risks."""
    latencies = [s.reopen_probe_ms for s in snapshots] or [0.0]
    stall_count = sum(
        1
        for s in snapshots
        if s.reopen_probe_ms >= stall_threshold_ms
        or s.reopen_probe_status not in ("ok_16khz_mono_query", "not_run", "unsupported_platform")
    )
    drift_count = sum(
        1
        for e in events
        if e.event_type in ("device_drift", "default_device_changed", "default_comms_changed")
    )
    lock_count = sum(
        1
        for e in events
        if e.event_type in ("wasapi_exclusive_lock", "wasapi_exclusive_lock_risk")
    )
    privacy_count = sum(
        1
        for e in events
        if e.event_type in ("mic_privacy_blocked", "mic_privacy_toggled")
    )

    causes: list[str] = []
    if lock_count > 0:
        causes.append("WASAPI exclusive-mode lock/contention with another active microphone app.")
    if drift_count > 0:
        causes.append("Capture endpoint or default Console/Comms device drift during listening.")
    if privacy_count > 0:
        causes.append("Windows Microphone Privacy consent set to Deny or toggled mid-session.")
    if stall_count > 0:
        causes.append(
            f"Slow or blocked 16kHz PCM stream re-open detected ({stall_count} sample(s))."
        )
    if any(e.event_type == "auto_listen_reopen_risk" for e in events):
        causes.append("Bluetooth HFP/A2DP switching latency delaying wake-word capture re-open.")

    return WatchAnalysis(
        samples_collected=len(snapshots),
        device_drift_count=drift_count,
        wasapi_lock_events=lock_count,
        mic_privacy_events=privacy_count,
        reopen_latency_min_ms=round(min(latencies), 3),
        reopen_latency_avg_ms=round(sum(latencies) / len(latencies), 3),
        reopen_latency_max_ms=round(max(latencies), 3),
        reopen_stall_count=stall_count,
        likely_causes=causes,
    )


def run_audio_events_harness(
    *,
    watch_seconds: float = 0.0,
    interval_s: float = 0.5,
) -> AudioEventsReport:
    """Run the read-only audio EVENTS harness for snapshot + optional live watch analysis."""
    started = datetime.now(tz=UTC).isoformat()
    baseline = collect_audio_snapshot()
    snapshots = [baseline]
    events = evaluate_baseline_audio_events(baseline)
    prev = baseline
    latest = baseline

    if watch_seconds > 0.0:
        deadline = time.monotonic() + watch_seconds
        step = max(0.1, interval_s)
        while time.monotonic() < deadline:
            time.sleep(min(step, max(0.05, deadline - time.monotonic())))
            curr = collect_audio_snapshot()
            snapshots.append(curr)
            events.extend(diff_audio_snapshots(prev, curr))
            prev = curr
            latest = curr

    analysis = analyze_watch_samples(snapshots, events)

    findings = [f"[{ev.severity.upper()}] {ev.event_type}: {ev.detail}" for ev in events]
    if analysis.reopen_stall_count > 0:
        findings.append(
            f"[WARNING] auto_listen_reopen_timing: {analysis.reopen_stall_count} slow/blocked "
            f"re-open probe(s) (max={analysis.reopen_latency_max_ms} ms)."
        )
    if not findings:
        findings.append("No audio drift, exclusive-lock, or privacy blockers observed.")

    recommendations: list[str] = []
    event_types = {ev.event_type for ev in events}
    if "wasapi_exclusive_lock_risk" in event_types or "wasapi_exclusive_lock" in event_types:
        recommendations.append(
            "Disable 'Allow applications to take exclusive control of this device' on your primary mic in Windows Sound -> Recording -> Properties -> Advanced."
        )
    if "default_comms_split" in event_types or "default_comms_changed" in event_types:
        recommendations.append(
            "Align Windows Default Device and Default Communications Device to the same wired/primary microphone."
        )
    if "auto_listen_reopen_risk" in event_types or analysis.reopen_stall_count > 0:
        recommendations.append(
            "Avoid Bluetooth HFP for always-on wake-word capture, or keep a dedicated wired/built-in mic as Windows default input."
        )
    if "mic_privacy_blocked" in event_types or "mic_privacy_toggled" in event_types:
        recommendations.append(
            "Verify Windows Privacy & security -> Microphone -> Let desktop apps access your microphone is On."
        )

    return AudioEventsReport(
        started_utc=started,
        completed_utc=datetime.now(tz=UTC).isoformat(),
        watch_seconds=watch_seconds,
        samples_collected=len(snapshots),
        baseline=baseline,
        latest=latest,
        events=events,
        watch_analysis=analysis,
        findings=findings,
        recommendations=recommendations,
    )


def evaluate_audio_findings(report: AudioDiagnosticReport) -> AudioDiagnosticReport:
    """Populate deterministic findings and OS-level recommendations."""
    findings: list[str] = []
    recommendations: list[str] = []

    if not report.capture_devices:
        findings.append("No active Windows audio capture (microphone) devices detected.")
        recommendations.append(
            "Verify microphone connection and Windows Sound Settings -> Input."
        )
    elif any(dev.bluetooth_suspected for dev in report.capture_devices):
        findings.append(
            "Bluetooth Hands-Free/Headset capture device present; HFP profile switching can stall open-mic."
        )
        recommendations.append(
            "Test open-mic against a non-Bluetooth wired/built-in mic or lock Windows default input device."
        )

    for label, value in (
        ("User microphone consent", report.mic_consent_user),
        ("Desktop (NonPackaged) microphone consent", report.mic_consent_non_packaged),
        ("Machine microphone consent", report.mic_consent_machine),
    ):
        if value.lower() == "deny":
            findings.append(f"{label} is set to Deny in Windows Privacy settings.")
            recommendations.append(
                "Enable Windows Settings -> Privacy & security -> Microphone -> Let desktop apps access your microphone."
            )

    if report.audiosrv_state not in ("running", "unsupported_platform"):
        findings.append(f"Windows Audio service (Audiosrv) state is '{report.audiosrv_state}'.")
        recommendations.append("Ensure the Windows Audio service (Audiosrv) is running.")

    if not findings:
        findings.append("No obvious OS-level microphone block detected in read-only checks.")

    report.findings = findings
    report.recommendations = recommendations
    return report


def run_audio_diagnostics() -> AudioDiagnosticReport:
    """Run read-only Windows audio diagnostics without touching Jarvis."""
    snap = collect_audio_snapshot()
    report = AudioDiagnosticReport(
        timestamp_utc=snap.timestamp_utc,
        platform=snap.platform,
        capture_devices=snap.capture_devices,
        mic_consent_user=snap.mic_consent_user,
        mic_consent_non_packaged=snap.mic_consent_non_packaged,
        mic_consent_machine=snap.mic_consent_machine,
        audiosrv_state=snap.audiosrv_state,
    )
    return evaluate_audio_findings(report)
