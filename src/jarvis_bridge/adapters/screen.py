"""Read-only Screen adapter via supported Windows APIs (GDI/User32) or mock."""

from __future__ import annotations

import ctypes
import hashlib
import struct
import sys
import zlib
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from jarvis_bridge.adapters.base import AdapterHealth
from jarvis_bridge.config import BridgeConfig, assert_path_allowed
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate, RiskTier

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0
_BI_RGB = 0
_MONITORINFOF_PRIMARY = 1


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def encode_rgba_png(width: int, height: int, bgra_top_down: bytes) -> bytes:
    """Encode raw top-down BGRA pixel buffer to a valid PNG using stdlib zlib."""
    stride = width * 4
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        row_start = y * stride
        row = bgra_top_down[row_start : row_start + stride]
        for i in range(0, len(row), 4):
            b, g, r, _a = row[i : i + 4]
            rows.extend((r, g, b, 255))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack("!I", len(payload)) + tag + payload + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class ScreenBackend(Protocol):
    """Read-only screen backend interface."""

    backend_name: str

    def list_displays(self) -> list[dict[str, Any]]: ...

    def active_window(self) -> dict[str, Any]: ...

    def capture_primary_png(self) -> tuple[int, int, bytes]: ...


class WindowsScreenBackend:
    """Read-only Windows User32/GDI32 screen backend."""

    backend_name = "win32_gdi"

    def list_displays(self) -> list[dict[str, Any]]:
        if sys.platform != "win32":
            return []

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        monitor_enum_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(_RECT),
            wintypes.LPARAM,
        )
        user32.EnumDisplayMonitors.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(_RECT),
            monitor_enum_proc,
            wintypes.LPARAM,
        ]
        user32.EnumDisplayMonitors.restype = wintypes.BOOL
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL

        displays: list[dict[str, Any]] = []

        @monitor_enum_proc
        def _cb(hmon: Any, _hdc: Any, _rect: Any, _lparam: Any) -> int:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                w = info.rcWork
                displays.append(
                    {
                        "index": len(displays),
                        "is_primary": bool(info.dwFlags & _MONITORINFOF_PRIMARY),
                        "bounds": {
                            "left": r.left,
                            "top": r.top,
                            "right": r.right,
                            "bottom": r.bottom,
                            "width": r.right - r.left,
                            "height": r.bottom - r.top,
                        },
                        "work_area": {
                            "left": w.left,
                            "top": w.top,
                            "right": w.right,
                            "bottom": w.bottom,
                        },
                    }
                )
            return 1

        user32.EnumDisplayMonitors(None, None, _cb, 0)
        return displays

    def active_window(self) -> dict[str, Any]:
        if sys.platform != "win32":
            return {"platform": sys.platform, "available": False}

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL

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

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {"available": False}

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        proc_name = "unknown"
        proc_path_lower = ""
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if handle:
            try:
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(len(buf))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    proc_path_lower = buf.value.lower()
                    proc_name = Path(buf.value).name
            finally:
                kernel32.CloseHandle(handle)

        # Hard boundary: never read Jarvis window text/UI state.
        if "jarvis" in proc_name.lower() or "\\jarvis\\" in proc_path_lower:
            return {
                "available": True,
                "process_name": "jarvis_redacted",
                "title": "[REDACTED_JARVIS_UI]",
                "pid": int(pid.value),
            }

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            tbuf = ctypes.create_unicode_buffer(min(length + 1, 512))
            user32.GetWindowTextW(hwnd, tbuf, len(tbuf))
            title = tbuf.value

        rect = _RECT()
        bounds: dict[str, int] | None = None
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            bounds = {
                "left": rect.left,
                "top": rect.top,
                "right": rect.right,
                "bottom": rect.bottom,
                "width": rect.right - rect.left,
                "height": rect.bottom - rect.top,
            }

        return {
            "available": True,
            "process_name": proc_name,
            "pid": int(pid.value),
            "title": title,
            "bounds": bounds,
        }

    def capture_primary_png(self) -> tuple[int, int, bytes]:
        if sys.platform != "win32":
            raise BridgeError(
                BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                "Screen capture is only supported on Windows.",
            )

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int

        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        gdi32.BitBlt.restype = wintypes.BOOL
        gdi32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL

        width = user32.GetSystemMetrics(_SM_CXSCREEN)
        height = user32.GetSystemMetrics(_SM_CYSCREEN)
        if width <= 0 or height <= 0:
            raise BridgeError(
                BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                f"Invalid primary screen dimensions ({width}x{height}).",
            )

        hdc_screen = user32.GetDC(None)
        if not hdc_screen:
            raise BridgeError(
                BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                "Failed to acquire screen DC.",
            )
        hdc_mem = None
        hbmp = None
        old_obj = None
        try:
            hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
            hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
            old_obj = gdi32.SelectObject(hdc_mem, hbmp)
            if not gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, 0, 0, _SRCCOPY):
                raise BridgeError(
                    BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                    "BitBlt failed during screen capture.",
                )

            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height  # top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = _BI_RGB

            buf = ctypes.create_string_buffer(width * height * 4)
            lines = gdi32.GetDIBits(
                hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), _DIB_RGB_COLORS
            )
            if lines != height:
                raise BridgeError(
                    BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                    f"GetDIBits returned {lines} lines (expected {height}).",
                )
            png_bytes = encode_rgba_png(width, height, buf.raw)
            return width, height, png_bytes
        finally:
            if hdc_mem and old_obj:
                gdi32.SelectObject(hdc_mem, old_obj)
            if hbmp:
                gdi32.DeleteObject(hbmp)
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)


class MockScreenBackend:
    """Deterministic mock ScreenBackend for unit tests."""

    backend_name = "mock"

    def list_displays(self) -> list[dict[str, Any]]:
        return [
            {
                "index": 0,
                "is_primary": True,
                "bounds": {"left": 0, "top": 0, "right": 1920, "bottom": 1080, "width": 1920, "height": 1080},
                "work_area": {"left": 0, "top": 0, "right": 1920, "bottom": 1040},
            }
        ]

    def active_window(self) -> dict[str, Any]:
        return {
            "available": True,
            "process_name": "explorer.exe",
            "pid": 1234,
            "title": "Workspace",
            "bounds": {"left": 0, "top": 0, "right": 1200, "bottom": 800, "width": 1200, "height": 800},
        }

    def capture_primary_png(self) -> tuple[int, int, bytes]:
        # 2x2 solid blue pixel buffer (BGRA)
        bgra = b"\xff\x00\x00\xff" * 4
        return 2, 2, encode_rgba_png(2, 2, bgra)


class ScreenAdapter:
    """Read-only Screen adapter using supported OS display/window APIs."""

    name = "screen"

    def __init__(
        self,
        *,
        config: BridgeConfig,
        approval_gate: ApprovalGate,
        backend: ScreenBackend | None = None,
    ) -> None:
        self.config = config
        self.screen_config = config.screen
        self.approval_gate = approval_gate
        self.backend = backend or WindowsScreenBackend()

    def health_check(self) -> AdapterHealth:
        if not self.screen_config.enabled:
            return AdapterHealth(
                name=self.name,
                ok=False,
                configured=False,
                status="disabled",
                transport=self.backend.backend_name,
                detail="Screen adapter disabled in config.",
            )
        displays = self.backend.list_displays()
        return AdapterHealth(
            name=self.name,
            ok=True,
            configured=True,
            status="ready",
            transport=self.backend.backend_name,
            detail=f"Read-only screen backend active ({len(displays)} display(s) detected).",
        )

    def list_displays(self) -> dict[str, Any]:
        self.approval_gate.evaluate(
            adapter=self.name,
            action="list_displays",
            risk_tier=RiskTier.READ,
            params={},
            summary="List active OS displays",
        )
        displays = self.backend.list_displays()
        return {
            "status": "allowed",
            "risk_tier": RiskTier.READ.value,
            "count": len(displays),
            "displays": displays,
        }

    def active_window(self) -> dict[str, Any]:
        self.approval_gate.evaluate(
            adapter=self.name,
            action="active_window",
            risk_tier=RiskTier.READ,
            params={},
            summary="Inspect foreground window metadata (non-Jarvis)",
        )
        info = self.backend.active_window()
        return {
            "status": "allowed",
            "risk_tier": RiskTier.READ.value,
            "window": info,
        }

    def capture_screen(self, *, save_file: bool = False) -> dict[str, Any]:
        self.approval_gate.evaluate(
            adapter=self.name,
            action="capture_screen",
            risk_tier=RiskTier.READ,
            params={"save_file": save_file},
            summary="Capture primary display (read-only)",
        )
        width, height, png_bytes = self.backend.capture_primary_png()
        digest = hashlib.sha256(png_bytes).hexdigest()

        saved_path: str | None = None
        if save_file and self.screen_config.allow_capture_file:
            capture_dir = assert_path_allowed(
                self.screen_config.capture_dir,
                bridge_root=self.config.bridge_root,
                require_within_bridge=True,
            )
            capture_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
            out_file = assert_path_allowed(
                capture_dir / f"screen_{stamp}_{digest[:8]}.png",
                bridge_root=self.config.bridge_root,
                require_within_bridge=True,
            )
            out_file.write_bytes(png_bytes)
            saved_path = str(out_file)

        return {
            "status": "allowed",
            "risk_tier": RiskTier.READ.value,
            "width": width,
            "height": height,
            "bytes": len(png_bytes),
            "sha256": digest,
            "saved_path": saved_path,
        }
