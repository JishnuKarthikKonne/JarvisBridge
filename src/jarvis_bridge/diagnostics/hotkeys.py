"""Read-only Windows hotkey, IME language-toggle, and UIPI elevation diagnostics."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]


_TOGGLE_SUBKEY = r"Keyboard Layout\Toggle"
_STICKY_KEYS_SUBKEY = r"Control Panel\Accessibility\StickyKeys"

_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_NOREPEAT = 0x4000
_ERROR_HOTKEY_ALREADY_REGISTERED = 1409

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION = 20

_HOTKEY_TOGGLE_LABELS = {
    "1": "Left Alt + Shift",
    "2": "Ctrl + Shift (CONFLICTS with Ctrl+Shift tap)",
    "3": "Not Assigned (disabled)",
    "4": "Grave Accent (`)",
}


class _TOKEN_ELEVATION_STRUCT(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


@dataclass(frozen=True)
class HotkeyProbeResult:
    """Result of a non-destructive RegisterHotKey availability check."""

    shortcut: str
    status: str
    win32_error: int | None = None


@dataclass(frozen=True)
class ForegroundWindowInfo:
    """Minimal read-only foreground window info for UIPI elevation checks."""

    process_name: str
    pid: int
    elevated: bool | None


@dataclass
class HotkeyDiagnosticReport:
    """Structured read-only hotkey diagnostic output."""

    timestamp_utc: str
    platform: str
    layout_hotkey_code: str = "unset"
    layout_hotkey_meaning: str = "unset"
    language_hotkey_code: str = "unset"
    sticky_keys_flags: str = "unset"
    sticky_keys_enabled: bool = False
    foreground_window: ForegroundWindowInfo | None = None
    hotkey_probes: list[HotkeyProbeResult] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_reg_str(subkey: str, value_name: str) -> str | None:
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
            return str(value)
    except OSError:
        return None


def decode_layout_toggle(code: str | None) -> tuple[str, str]:
    """Decode HKCU\\Keyboard Layout\\Toggle values."""
    if not code:
        return "unset", "Windows default (often Alt+Shift or Ctrl+Shift depending on OS locale)"
    cleaned = code.strip()
    return cleaned, _HOTKEY_TOGGLE_LABELS.get(cleaned, f"Unknown code ({cleaned})")


def is_sticky_keys_enabled(flags_raw: str | None) -> bool:
    """Return True if StickyKeys bit 0x1 is set in Accessibility\\StickyKeys\\Flags."""
    if not flags_raw:
        return False
    try:
        return bool(int(flags_raw.strip()) & 0x1)
    except ValueError:
        return False


def _probe_register_hotkey(shortcut: str, modifiers: int, vk: int, probe_id: int) -> HotkeyProbeResult:
    if sys.platform != "win32":
        return HotkeyProbeResult(shortcut=shortcut, status="unsupported_platform")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL

    ok = user32.RegisterHotKey(None, probe_id, modifiers, vk)
    if ok:
        user32.UnregisterHotKey(None, probe_id)
        return HotkeyProbeResult(shortcut=shortcut, status="available", win32_error=0)

    err = ctypes.get_last_error()
    if err == _ERROR_HOTKEY_ALREADY_REGISTERED:
        return HotkeyProbeResult(
            shortcut=shortcut,
            status="already_registered_by_another_app",
            win32_error=err,
        )
    return HotkeyProbeResult(shortcut=shortcut, status="probe_error", win32_error=err)


def _inspect_foreground_window() -> ForegroundWindowInfo | None:
    if sys.platform != "win32":
        return None

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None

    proc_handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not proc_handle:
        return ForegroundWindowInfo(process_name="protected_or_elevated", pid=int(pid.value), elevated=True)

    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        proc_name = "unknown"
        if kernel32.QueryFullProcessImageNameW(proc_handle, 0, buf, ctypes.byref(size)):
            proc_name = Path(buf.value).name

        elevated: bool | None = None
        token = wintypes.HANDLE()
        if advapi32.OpenProcessToken(proc_handle, _TOKEN_QUERY, ctypes.byref(token)):
            try:
                elev = _TOKEN_ELEVATION_STRUCT()
                ret_len = wintypes.DWORD(0)
                if advapi32.GetTokenInformation(
                    token,
                    _TOKEN_ELEVATION,
                    ctypes.byref(elev),
                    ctypes.sizeof(elev),
                    ctypes.byref(ret_len),
                ):
                    elevated = bool(elev.TokenIsElevated)
            finally:
                kernel32.CloseHandle(token)

        return ForegroundWindowInfo(process_name=proc_name, pid=int(pid.value), elevated=elevated)
    finally:
        kernel32.CloseHandle(proc_handle)


def evaluate_hotkey_findings(report: HotkeyDiagnosticReport) -> HotkeyDiagnosticReport:
    """Populate deterministic findings and OS-level remediation hints."""
    findings: list[str] = []
    recommendations: list[str] = []

    if report.layout_hotkey_code == "2" or report.language_hotkey_code == "2":
        findings.append(
            "Windows Input Language / Keyboard Layout toggle is bound to Ctrl+Shift (code '2')."
        )
        recommendations.append(
            "In Windows Advanced keyboard settings -> Input language hot keys, set 'Between input languages' to '(None)'."
        )

    if report.sticky_keys_enabled:
        findings.append("Windows StickyKeys is enabled and may latch Ctrl/Shift modifier state.")
        recommendations.append("Disable StickyKeys in Windows Accessibility -> Keyboard settings.")

    for probe in report.hotkey_probes:
        if probe.status == "already_registered_by_another_app":
            findings.append(
                f"{probe.shortcut} is already claimed via RegisterHotKey by another running application."
            )
            recommendations.append(
                f"Check apps like Edge/Chrome, Teams, PowerToys, NVIDIA overlay, or OneNote for conflicting {probe.shortcut} bindings."
            )

    if report.foreground_window and report.foreground_window.elevated:
        findings.append(
            f"Foreground window '{report.foreground_window.process_name}' is elevated (UIPI blocks non-elevated keyboard hooks)."
        )

    if not findings:
        findings.append("No active OS-level hotkey conflict detected during read-only check.")

    report.findings = findings
    report.recommendations = recommendations
    return report


def run_hotkey_diagnostics(*, probe_hotkeys: bool = True) -> HotkeyDiagnosticReport:
    """Run read-only Windows hotkey and UIPI diagnostics without touching Jarvis."""
    now = datetime.now(tz=UTC).isoformat()
    if sys.platform != "win32" or winreg is None:
        report = HotkeyDiagnosticReport(timestamp_utc=now, platform=sys.platform)
        return evaluate_hotkey_findings(report)

    layout_raw = _read_reg_str(_TOGGLE_SUBKEY, "Layout Hotkey")
    lang_raw = _read_reg_str(_TOGGLE_SUBKEY, "Language Hotkey")
    hotkey_raw = _read_reg_str(_TOGGLE_SUBKEY, "Hotkey")
    effective_layout = layout_raw or hotkey_raw
    layout_code, layout_meaning = decode_layout_toggle(effective_layout)

    sticky_flags = _read_reg_str(_STICKY_KEYS_SUBKEY, "Flags") or "unset"

    probes: list[HotkeyProbeResult] = []
    if probe_hotkeys:
        mods = _MOD_CONTROL | _MOD_SHIFT | _MOD_NOREPEAT
        probes.append(_probe_register_hotkey("Ctrl+Shift+S", mods, ord("S"), 0x7A01))
        probes.append(_probe_register_hotkey("Ctrl+Shift+A", mods, ord("A"), 0x7A02))

    report = HotkeyDiagnosticReport(
        timestamp_utc=now,
        platform=sys.platform,
        layout_hotkey_code=layout_code,
        layout_hotkey_meaning=layout_meaning,
        language_hotkey_code=lang_raw or "unset",
        sticky_keys_flags=sticky_flags,
        sticky_keys_enabled=is_sticky_keys_enabled(sticky_flags),
        foreground_window=_inspect_foreground_window(),
        hotkey_probes=probes,
    )
    return evaluate_hotkey_findings(report)
