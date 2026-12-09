"""Tests for read-only Screen adapter."""

from __future__ import annotations

from pathlib import Path

from jarvis_bridge.adapters.screen import MockScreenBackend, ScreenAdapter
from jarvis_bridge.config import BridgeConfig
from jarvis_bridge.security.approval import ApprovalGate


def test_screen_adapter_reads_displays_window_and_saves_capture_inside_bridge(
    tmp_path: Path,
) -> None:
    cfg = BridgeConfig(bridge_root=tmp_path)
    gate = ApprovalGate()
    adapter = ScreenAdapter(config=cfg, approval_gate=gate, backend=MockScreenBackend())

    health = adapter.health_check()
    assert health.ok is True
    assert health.transport == "mock"

    displays = adapter.list_displays()
    assert displays["count"] == 1
    assert displays["displays"][0]["is_primary"] is True

    win = adapter.active_window()
    assert win["window"]["process_name"] == "explorer.exe"

    cap = adapter.capture_screen(save_file=True)
    assert cap["width"] == 2
    assert cap["height"] == 2
    assert cap["saved_path"] is not None
    saved = Path(cap["saved_path"])
    assert saved.is_file()
    assert saved.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert tmp_path in saved.parents
