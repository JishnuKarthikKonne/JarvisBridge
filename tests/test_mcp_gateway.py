"""Tests for MCP gateway tools and HTTP approval routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from jarvis_bridge.adapters.gmail import GmailAdapter, MockGmailTransport
from jarvis_bridge.adapters.outlook import MockOutlookTransport, OutlookAdapter
from jarvis_bridge.adapters.screen import MockScreenBackend, ScreenAdapter
from jarvis_bridge.adapters.whatsapp import MockWhatsAppTransport, WhatsAppAdapter
from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    GmailConfig,
    OutlookConfig,
    WhatsAppConfig,
)
from jarvis_bridge.credentials import InMemoryCredentialStore
from jarvis_bridge.security.approval import ApprovalGate


def _build_test_app(tmp_path: Path):
    cfg = BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(transport="mock"),
        outlook=OutlookConfig(transport="mock"),
        whatsapp=WhatsAppConfig(transport="mock"),
    )
    store = InMemoryCredentialStore()
    gate = ApprovalGate()
    gmail_transport = MockGmailTransport()
    gmail = GmailAdapter(config=cfg.gmail, transport=gmail_transport, approval_gate=gate)
    outlook = OutlookAdapter(
        config=cfg.outlook, transport=MockOutlookTransport(), approval_gate=gate
    )
    whatsapp = WhatsAppAdapter(
        config=cfg.whatsapp, transport=MockWhatsAppTransport(), approval_gate=gate
    )
    screen = ScreenAdapter(config=cfg, approval_gate=gate, backend=MockScreenBackend())
    app = create_app(
        cfg,
        credential_store=store,
        approval_gate=gate,
        gmail_adapter=gmail,
        outlook_adapter=outlook,
        whatsapp_adapter=whatsapp,
        screen_adapter=screen,
    )
    return app, gmail_transport, gate


def _extract_mcp_json(result: object) -> dict:
    # mcp 2.x call_tool returns (content_blocks, structured_dict) or CallToolResult
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    if hasattr(result, "structuredContent") and isinstance(result.structuredContent, dict):
        return result.structuredContent
    content = result[0] if isinstance(result, tuple) else getattr(result, "content", [])
    return json.loads(content[0].text)


def test_mcp_gateway_exposes_health_and_safe_gmail_tools(tmp_path: Path) -> None:
    app, transport, _ = _build_test_app(tmp_path)
    try:
        mcp = app.state.mcp_server
        tools = asyncio.run(mcp.list_tools())
        tool_names = {tool.name for tool in tools}
        assert {
            "bridge.health",
            "gmail.search",
            "gmail.list",
            "gmail.read",
            "gmail.drafts.list",
            "gmail.draft.create",
            "gmail.send",
            "gmail.delete",
            "outlook.search",
            "outlook.list",
            "outlook.read",
            "outlook.draft.create",
            "outlook.send",
            "outlook.delete",
            "whatsapp.status",
            "whatsapp.draft.create",
            "whatsapp.send",
            "files.list",
            "files.search",
            "files.read",
            "files.write",
            "files.delete",
            "screen.displays",
            "screen.active_window",
            "screen.capture",
        }.issubset(tool_names)

        health_res = _extract_mcp_json(asyncio.run(mcp.call_tool("bridge.health", {})))
        assert health_res["liveness"]["status"] == "ok"
        assert health_res["readiness"]["status"] == "ready"
        adapter_names = {a["name"] for a in health_res["readiness"]["adapters"]}
        assert adapter_names == {"gmail", "outlook", "whatsapp", "files", "screen"}

        # Verify scoped path error surfaces clear error_code through MCP.
        bad_file = _extract_mcp_json(
            asyncio.run(mcp.call_tool("files.read", {"path": r"C:\Users\jishn\Jarvis"}))
        )
        assert bad_file["ok"] is False
        assert bad_file["error_code"] == "PATH_FORBIDDEN"

        search_res = _extract_mcp_json(
            asyncio.run(mcp.call_tool("gmail.search", {"query": "receipt", "max_results": 5}))
        )
        assert search_res["count"] == 1
        assert search_res["messages"][0]["id"] == "msg-2"

        # Draft via MCP defaults to preview_only without creating draft.
        draft_preview = _extract_mcp_json(
            asyncio.run(
                mcp.call_tool(
                    "gmail.draft.create",
                    {"to": "alice@example.com", "subject": "Hi", "body": "Body"},
                )
            )
        )
        assert draft_preview["status"] == "preview_only"
        assert len(transport.drafts) == 0

        # Send via MCP is hard-blocked pending approval.
        send_blocked = _extract_mcp_json(
            asyncio.run(
                mcp.call_tool(
                    "gmail.send",
                    {"to": "alice@example.com", "subject": "Hi", "body": "Body"},
                )
            )
        )
        assert send_blocked["status"] == "blocked_pending_approval"
        assert len(transport.sent) == 0
    finally:
        for handler in list(app.state.logger.handlers):
            app.state.logger.removeHandler(handler)
            handler.close()


def test_http_approval_endpoints_unblock_exact_draft_only(tmp_path: Path) -> None:
    app, transport, _ = _build_test_app(tmp_path)
    try:
        with TestClient(app) as client:
            ready = client.get("/readyz")
            assert ready.status_code == 200
            ready_adapters = {a["name"] for a in ready.json()["adapters"]}
            assert ready_adapters == {"gmail", "outlook", "whatsapp", "files", "screen"}

            mcp = app.state.mcp_server
            preview = _extract_mcp_json(
                asyncio.run(
                    mcp.call_tool(
                        "gmail.draft.create",
                        {"to": "bob@example.com", "subject": "Agenda", "body": "Notes"},
                    )
                )
            )
            approval_id = preview["ticket"]["approval_id"]
            payload_hash = preview["ticket"]["payload_hash"]

            pending = client.get("/approvals").json()
            assert pending["count"] == 1

            # Wrong hash rejected.
            bad = client.post(
                f"/approvals/{approval_id}/approve",
                json={"expected_hash": "a" * 64, "approver": "jishn"},
            )
            assert bad.status_code == 400

            # Exact hash approved.
            ok = client.post(
                f"/approvals/{approval_id}/approve",
                json={"expected_hash": payload_hash, "approver": "jishn"},
            )
            assert ok.status_code == 200
            assert ok.json()["status"] == "approved"

            committed = _extract_mcp_json(
                asyncio.run(
                    mcp.call_tool(
                        "gmail.draft.create",
                        {
                            "to": "bob@example.com",
                            "subject": "Agenda",
                            "body": "Notes",
                            "approval_id": approval_id,
                        },
                    )
                )
            )
            assert committed["status"] == "draft_created"
            assert len(transport.drafts) == 1
    finally:
        for handler in list(app.state.logger.handlers):
            app.state.logger.removeHandler(handler)
            handler.close()
