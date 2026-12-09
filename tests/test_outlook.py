"""Tests for Outlook adapter (search/list/read/draft + approval-gated send/delete)."""

from __future__ import annotations

import pytest

from jarvis_bridge.adapters.outlook import (
    MockOutlookTransport,
    OutlookAdapter,
    OutlookGraphTransport,
)
from jarvis_bridge.config import OutlookConfig, ResilienceConfig
from jarvis_bridge.credentials import CredentialTarget, InMemoryCredentialStore
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate, ApprovalRequiredError


def _make_outlook() -> tuple[OutlookAdapter, MockOutlookTransport, ApprovalGate]:
    transport = MockOutlookTransport()
    gate = ApprovalGate()
    adapter = OutlookAdapter(
        config=OutlookConfig(transport="mock"),
        transport=transport,
        approval_gate=gate,
        resilience_config=ResilienceConfig(max_attempts=2, base_delay_s=0.0, max_delay_s=0.05),
    )
    return adapter, transport, gate


def test_outlook_read_search_list_and_draft_flow() -> None:
    adapter, transport, gate = _make_outlook()

    assert adapter.list_messages()["count"] == 2
    assert adapter.search("sprint")["count"] == 1
    assert adapter.read_message("olk-2")["message"]["subject"] == "Design review invite"

    preview = adapter.create_draft(to="lead@contoso.com", subject="Sync", body="Notes")
    assert preview["status"] == "preview_only"
    assert len(transport.drafts) == 0

    ticket = preview["ticket"]
    gate.approve(ticket["approval_id"], expected_hash=ticket["payload_hash"], approver="jishn")
    created = adapter.create_draft(
        to="lead@contoso.com",
        subject="Sync",
        body="Notes",
        approval_id=ticket["approval_id"],
    )
    assert created["status"] == "draft_created"
    assert len(transport.drafts) == 1


def test_outlook_send_and_delete_require_exact_approval() -> None:
    adapter, transport, gate = _make_outlook()

    blocked_send = adapter.send_message(to="lead@contoso.com", subject="Go", body="Now")
    assert blocked_send["status"] == "blocked_pending_approval"
    assert len(transport.sent) == 0

    with pytest.raises(ApprovalRequiredError):
        adapter.send_message(
            to="lead@contoso.com",
            subject="Go",
            body="Now",
            approval_id=blocked_send["ticket"]["approval_id"],
        )

    ticket = blocked_send["ticket"]
    gate.approve(ticket["approval_id"], expected_hash=ticket["payload_hash"], approver="jishn")
    sent = adapter.send_message(
        to="lead@contoso.com",
        subject="Go",
        body="Now",
        approval_id=ticket["approval_id"],
    )
    assert sent["status"] == "sent"
    assert len(transport.sent) == 1

    blocked_del = adapter.delete_message(message_id="olk-1")
    assert blocked_del["status"] == "blocked_pending_approval"
    assert len(transport.deleted) == 0


def test_outlook_graph_health_when_unconfigured() -> None:
    store = InMemoryCredentialStore()
    transport = OutlookGraphTransport(OutlookConfig(transport="graph_rest"), store)
    health = transport.health_check()
    assert health.ok is True
    assert health.configured is False
    assert health.status == "unconfigured"

    with pytest.raises(BridgeError) as exc_info:
        transport.list_messages(5)
    assert exc_info.value.code is BridgeErrorCode.AUTH_MISSING

    store.set_secret(CredentialTarget(adapter="outlook", account="default"), "tok")
    assert transport.health_check().configured is True
