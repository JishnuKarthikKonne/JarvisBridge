"""P4 acceptance tests: 12 core.* MCP tools, schemas, stdio round-trip, and kill guard."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    CoreConfig,
    CoreLlmConfig,
    FilesConfig,
    GmailConfig,
    OutlookConfig,
    ScreenConfig,
    WhatsAppConfig,
)
from jarvis_bridge.core.mcp_tools import CORE_MCP_TOOL_NAMES
from jarvis_bridge.credentials import InMemoryCredentialStore


def _close_app_loggers(app) -> None:
    for handler in list(app.state.logger.handlers):
        app.state.logger.removeHandler(handler)
        handler.close()


def _extract_mcp_payload(res: Any) -> dict[str, Any]:
    structured = getattr(res, "structured_content", None) or getattr(
        res, "structuredContent", None
    )
    if isinstance(structured, dict):
        return structured
    return json.loads(res.content[0].text)


def test_http_mcp_exposes_12_core_tools_with_valid_schemas_and_kill_blocks(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=True, transport="mock"),
        outlook=OutlookConfig(enabled=False),
        whatsapp=WhatsAppConfig(enabled=False),
        files=FilesConfig(enabled=True),
        screen=ScreenConfig(enabled=False),
        core=CoreConfig(
            extra_stop_files=[],
            auto_import_jarvis_memory=False,
            llm=CoreLlmConfig(ollama_base="http://127.0.0.1:59999", timeout_s=0.1, max_retries=0),
        ),
    )
    app = create_app(cfg, credential_store=InMemoryCredentialStore(), enable_scheduler=False)
    try:
        mcp_tools = {t.name: t for t in app.state.mcp_server._tool_manager.list_tools()}
        for name in CORE_MCP_TOOL_NAMES:
            assert name in mcp_tools, f"Missing MCP tool: {name}"
            params = mcp_tools[name].parameters
            assert isinstance(params, dict)
            assert params.get("type") == "object"

        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            # Verify /mcp HTTP endpoint responds to JSON-RPC tools/list
            resp = client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert resp.status_code == 200
            tools = resp.json()["result"]["tools"]
            core_names = sorted(t["name"] for t in tools if t["name"].startswith("core."))
            assert core_names == sorted(CORE_MCP_TOOL_NAMES)

            # Round-trip core.remember -> core.recall -> core.get_brief over /mcp HTTP
            rem_resp = client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "core.remember",
                        "arguments": {"text": "VLSI test covers scan chains", "kind": "fact"},
                    },
                },
            )
            assert rem_resp.status_code == 200

            rec_resp = client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "core.recall",
                        "arguments": {"query": "scan chains", "k": 3},
                    },
                },
            )
            assert rec_resp.status_code == 200
            rec_data = json.loads(rec_resp.json()["result"]["content"][0]["text"])
            assert len(rec_data["matches"]) >= 1

            # Trigger core.kill over MCP and prove subsequent core.remember is blocked
            kill_resp = client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "core.kill", "arguments": {"reason": "test_mcp_kill"}},
                },
            )
            assert kill_resp.status_code == 200
            assert app.state.kill_switch.is_halted() is True

            blocked_resp = client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "core.remember",
                        "arguments": {"text": "Should be blocked"},
                    },
                },
            )
            blocked_data = json.loads(blocked_resp.json()["result"]["content"][0]["text"])
            assert blocked_data["ok"] is False
            assert blocked_data["error_code"] == "PHASE_CAP_BLOCKED"
    finally:
        _close_app_loggers(app)


def test_stdio_mcp_roundtrip_remember_recall_brief(tmp_path: Path) -> None:
    cfg_toml = tmp_path / "core_mcp.toml"
    brain = tmp_path / "brain"
    (brain / "_context").mkdir(parents=True)
    (brain / "_context" / "notes.md").write_text("ATPG scan chain notes", encoding="utf-8")
    jarvis_ro = tmp_path / "jarvis_ro"
    jarvis_ro.mkdir()
    cfg_toml.write_text(
        "\n".join(
            [
                f'bridge_root = "{tmp_path.as_posix()}"',
                "[gmail]",
                'transport = "mock"',
                "[outlook]",
                "enabled = false",
                "[whatsapp]",
                "enabled = false",
                "[core]",
                "extra_stop_files = []",
                "auto_import_jarvis_memory = false",
                f'second_brain_root = "{brain.as_posix()}"',
                f'jarvis_data_dir = "{jarvis_ro.as_posix()}"',
                "[core.llm]",
                'ollama_base = "http://127.0.0.1:59999"',
                "timeout_s = 0.1",
            ]
        ),
        encoding="utf-8",
    )

    async def _run() -> dict[str, Any]:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "jarvis_bridge.cli", "--config", str(cfg_toml), "mcp-stdio"],
            env=dict(os.environ),
        )
        async with (
            stdio_client(params) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            await asyncio.wait_for(session.initialize(), timeout=10.0)
            tools_res = await asyncio.wait_for(session.list_tools(), timeout=10.0)
            names = {t.name for t in tools_res.tools}
            assert set(CORE_MCP_TOOL_NAMES).issubset(names)

            r_rem = _extract_mcp_payload(
                await session.call_tool(
                    "core.remember",
                    {"text": "Prepare VLSI Unit 1 BIST notes", "kind": "fact"},
                )
            )
            assert r_rem["id"].startswith("mem-")

            r_rec = _extract_mcp_payload(
                await session.call_tool("core.recall", {"query": "VLSI BIST", "k": 2})
            )
            assert len(r_rec["matches"]) >= 1

            r_brief = _extract_mcp_payload(
                await session.call_tool("core.get_brief", {"format": "json"})
            )
            assert len(r_brief["bullets"]) == 5

            r_goal = _extract_mcp_payload(
                await session.call_tool("core.set_goal", {"title": "Study VLSI Unit 1"})
            )
            assert r_goal["id"].startswith("goal-")

            r_goals = _extract_mcp_payload(await session.call_tool("core.list_goals", {}))
            assert len(r_goals["goals"]) == 1

            r_status = _extract_mcp_payload(await session.call_tool("core.status", {}))
            assert r_status["halted"] is False
            return r_status

    status = asyncio.run(_run())
    assert status["service"] == "jarvis-core"
