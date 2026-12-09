"""Tests for WhatsApp adapter skeleton (status + approval-gated drafts; no auto-send)."""

from __future__ import annotations

import pytest

from jarvis_bridge.adapters.whatsapp import (
    MockWhatsAppTransport,
    WhatsAppAdapter,
    WhatsAppCloudTransport,
)
from jarvis_bridge.config import WhatsAppConfig
from jarvis_bridge.credentials import InMemoryCredentialStore
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate


def test_whatsapp_mock_status_draft_and_send_blocking() -> None:
    transport = MockWhatsAppTransport()
    gate = ApprovalGate()
    adapter = WhatsAppAdapter(
        config=WhatsAppConfig(transport="mock"),
        transport=transport,
        approval_gate=gate,
    )

    st = adapter.status()
    assert st["whatsapp"]["auto_send_enabled"] is False

    preview = adapter.create_draft(to="+15550100", body="Running 5m late")
    assert preview["status"] == "preview_only"
    assert len(transport.drafts) == 0

    ticket = preview["ticket"]
    gate.approve(ticket["approval_id"], expected_hash=ticket["payload_hash"], approver="jishn")
    created = adapter.create_draft(
        to="+15550100",
        body="Running 5m late",
        approval_id=ticket["approval_id"],
    )
    assert created["status"] == "draft_created"
    assert len(transport.drafts) == 1

    blocked_send = adapter.send_message(to="+15550100", body="Hi")
    assert blocked_send["status"] == "blocked_pending_approval"
    assert len(transport.sent) == 0


def test_whatsapp_cloud_skeleton_never_auto_sends() -> None:
    store = InMemoryCredentialStore()
    transport = WhatsAppCloudTransport(WhatsAppConfig(transport="cloud_api"), store)
    gate = ApprovalGate()
    adapter = WhatsAppAdapter(
        config=WhatsAppConfig(transport="cloud_api"),
        transport=transport,
        approval_gate=gate,
    )

    health = adapter.health_check()
    assert health.ok is True
    assert health.configured is False
    assert health.status == "unconfigured"

    blocked = adapter.send_message(to="+15550100", body="Hi")
    t = blocked["ticket"]
    gate.approve(t["approval_id"], expected_hash=t["payload_hash"], approver="jishn")
    with pytest.raises(BridgeError) as exc_info:
        adapter.send_message(to="+15550100", body="Hi", approval_id=t["approval_id"])
    assert exc_info.value.code is BridgeErrorCode.PHASE_CAP_BLOCKED
