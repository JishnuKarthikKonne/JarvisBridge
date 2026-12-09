"""End-to-end MCP stdio connection verification test."""

from __future__ import annotations

import asyncio

from jarvis_bridge.cli import _run_verify_stdio


def test_mcp_stdio_handshake_and_bridge_health() -> None:
    report = asyncio.run(_run_verify_stdio(None))
    assert report["ok"] is True
    assert report["transport"] == "stdio"
    assert report["server_name"] == "jarvisbridge"
    assert report["tool_count"] == 37
    assert "bridge.health" in report["tools"]
    assert "gmail.search" in report["tools"]
    assert "outlook.search" in report["tools"]
    assert "whatsapp.status" in report["tools"]
    assert "files.read" in report["tools"]
    assert "screen.displays" in report["tools"]
    assert "core.remember" in report["tools"]
    assert "core.get_brief" in report["tools"]
    assert "core.kill" in report["tools"]

    bh = report["bridge_health"]
    assert bh["liveness"]["status"] == "ok"
    assert bh["readiness"]["status"] == "ready"
    adapters = {a["name"] for a in bh["readiness"]["adapters"]}
    assert adapters == {"gmail", "outlook", "whatsapp", "files", "screen"}
