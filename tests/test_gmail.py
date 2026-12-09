"""Tests for safe Gmail adapter read/draft paths and high-risk blocking (mocked)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from jarvis_bridge.adapters.gmail import (
    GmailAdapter,
    GmailCliTransport,
    GmailOAuthRestTransport,
    GmailPhase1SafetyError,
    MockGmailTransport,
)
from jarvis_bridge.config import CredentialsConfig, GmailConfig
from jarvis_bridge.credentials import CredentialTarget, InMemoryCredentialStore
from jarvis_bridge.security.approval import ApprovalGate, ApprovalRequiredError


def _make_adapter() -> tuple[GmailAdapter, MockGmailTransport, ApprovalGate]:
    transport = MockGmailTransport()
    gate = ApprovalGate()
    adapter = GmailAdapter(
        config=GmailConfig(transport="mock"),
        transport=transport,
        approval_gate=gate,
    )
    return adapter, transport, gate


def test_gmail_read_search_list_work_without_approval() -> None:
    adapter, _, _ = _make_adapter()

    listed = adapter.list_messages(max_results=5)
    assert listed["status"] == "allowed"
    assert listed["count"] == 2

    searched = adapter.search("quarterly")
    assert searched["count"] == 1
    assert searched["messages"][0]["id"] == "msg-1"

    read = adapter.read_message("msg-2")
    assert read["message"]["subject"] == "Receipt #102"


def test_gmail_draft_is_preview_only_then_commits_after_approval() -> None:
    adapter, transport, gate = _make_adapter()

    preview = adapter.create_draft(
        to="alice@example.com",
        subject="Status",
        body="Draft body",
    )
    assert preview["status"] == "preview_only"
    assert len(transport.drafts) == 0

    ticket = preview["ticket"]
    gate.approve(
        ticket["approval_id"],
        expected_hash=ticket["payload_hash"],
        approver="jishn",
    )

    created = adapter.create_draft(
        to="alice@example.com",
        subject="Status",
        body="Draft body",
        approval_id=ticket["approval_id"],
    )
    assert created["status"] == "draft_created"
    assert len(transport.drafts) == 1
    assert transport.drafts[0]["subject"] == "Status"


def test_gmail_send_and_delete_blocked_until_exact_approval() -> None:
    adapter, transport, gate = _make_adapter()

    blocked_send = adapter.send_message(
        to="alice@example.com",
        subject="Urgent",
        body="Hello",
    )
    assert blocked_send["status"] == "blocked_pending_approval"
    assert blocked_send["allowed"] is False
    assert len(transport.sent) == 0

    # Supplying an unapproved ID raises ApprovalRequiredError.
    with pytest.raises(ApprovalRequiredError):
        adapter.send_message(
            to="alice@example.com",
            subject="Urgent",
            body="Hello",
            approval_id=blocked_send["ticket"]["approval_id"],
        )
    assert len(transport.sent) == 0

    # Approving exact ticket enables mock execution.
    ticket = blocked_send["ticket"]
    gate.approve(ticket["approval_id"], expected_hash=ticket["payload_hash"], approver="jishn")
    sent = adapter.send_message(
        to="alice@example.com",
        subject="Urgent",
        body="Hello",
        approval_id=ticket["approval_id"],
    )
    assert sent["status"] == "sent"
    assert len(transport.sent) == 1

    # Delete is likewise blocked until approved.
    blocked_del = adapter.delete_message(message_id="msg-1")
    assert blocked_del["status"] == "blocked_pending_approval"
    assert len(transport.deleted) == 0


def test_live_transports_enforces_unattended_and_phase1_safety() -> None:
    cli_transport = GmailCliTransport(GmailConfig(transport="cli"))
    with pytest.raises(GmailPhase1SafetyError):
        cli_transport.send_message(to="a@b.com", subject="x", body="y")
    with pytest.raises(GmailPhase1SafetyError):
        cli_transport.delete_message(message_id="msg-1")

    with patch("shutil.which", return_value="gmail.exe"), patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = '[{"id": "m1"}]'
        res = cli_transport.search_messages("is:unread", 5)
        assert res == [{"id": "m1"}]
        called_env = mock_run.call_args.kwargs["env"]
        assert called_env["AGY_UNATTENDED"] == "1"

    # Missing credentials maps cleanly to BridgeErrorCode.AUTH_MISSING.
    from jarvis_bridge.resilience import BridgeError, BridgeErrorCode

    with patch("shutil.which", return_value="gmail.exe"), patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 1
        mock_run.return_value.stderr = "failed to obtain credentials: no credentials found"
        mock_run.return_value.stdout = ""
        with pytest.raises(BridgeError) as auth_exc:
            cli_transport.search_messages("is:unread", 1)
        assert auth_exc.value.code is BridgeErrorCode.AUTH_MISSING

    store = InMemoryCredentialStore(CredentialsConfig().namespace)
    store.set_secret(CredentialTarget(adapter="gmail", account="default"), "ya29.mock-token")
    rest = GmailOAuthRestTransport(GmailConfig(transport="oauth_rest"), store)
    assert rest.health_check().ok is True
    with pytest.raises(GmailPhase1SafetyError):
        rest.send_message(to="a@b.com", subject="x", body="y")
    with pytest.raises(GmailPhase1SafetyError):
        rest.delete_message(message_id="msg-1")
