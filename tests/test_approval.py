"""Tests for per-action ApprovalGate blocking, preview, and single-use execution."""

from __future__ import annotations

import pytest

from jarvis_bridge.security.approval import (
    ApprovalGate,
    ApprovalRequiredError,
    ApprovalStatus,
    RiskTier,
)


def test_read_action_allowed_immediately() -> None:
    gate = ApprovalGate()
    decision = gate.evaluate(
        adapter="gmail",
        action="search",
        risk_tier=RiskTier.READ,
        params={"query": "is:unread"},
        summary="Search unread mail",
    )
    assert decision.allowed is True
    assert decision.status is ApprovalStatus.ALLOWED
    assert decision.ticket is None


def test_mutate_low_is_preview_only_until_approved() -> None:
    gate = ApprovalGate()
    params = {"to": "alice@example.com", "subject": "Hello", "body": "Draft text"}
    decision = gate.evaluate(
        adapter="gmail",
        action="create_draft",
        risk_tier=RiskTier.MUTATE_LOW,
        params=params,
        summary="Create draft",
    )
    assert decision.allowed is False
    assert decision.status is ApprovalStatus.PREVIEW_ONLY
    assert decision.ticket is not None

    with pytest.raises(ApprovalRequiredError):
        gate.consume_approved(
            decision.ticket.approval_id,
            adapter="gmail",
            action="create_draft",
            params=params,
        )

    approved = gate.approve(
        decision.ticket.approval_id,
        expected_hash=decision.ticket.payload_hash,
        approver="jishn",
    )
    assert approved.status is ApprovalStatus.APPROVED

    consumed = gate.consume_approved(
        decision.ticket.approval_id,
        adapter="gmail",
        action="create_draft",
        params=params,
    )
    assert consumed.status is ApprovalStatus.CONSUMED


def test_high_risk_blocked_rejects_hash_mismatch_and_replay() -> None:
    gate = ApprovalGate()
    params = {"to": "bob@example.com", "subject": "Wire", "body": "Confirm"}
    decision = gate.evaluate(
        adapter="gmail",
        action="send",
        risk_tier=RiskTier.HIGH_RISK,
        params=params,
        summary="Send email",
    )
    assert decision.allowed is False
    assert decision.status is ApprovalStatus.BLOCKED_PENDING_APPROVAL
    assert decision.ticket is not None

    with pytest.raises(ApprovalRequiredError):
        gate.approve(decision.ticket.approval_id, expected_hash="0" * 64)

    gate.approve(
        decision.ticket.approval_id,
        expected_hash=decision.ticket.payload_hash,
        approver="jishn",
    )

    # Mutating parameters after approval must fail.
    with pytest.raises(ApprovalRequiredError):
        gate.consume_approved(
            decision.ticket.approval_id,
            adapter="gmail",
            action="send",
            params={"to": "attacker@example.com", "subject": "Wire", "body": "Confirm"},
        )

    # Exact params succeed once.
    gate.consume_approved(
        decision.ticket.approval_id,
        adapter="gmail",
        action="send",
        params=params,
    )

    # Single-use replay must fail.
    with pytest.raises(ApprovalRequiredError):
        gate.consume_approved(
            decision.ticket.approval_id,
            adapter="gmail",
            action="send",
            params=params,
        )
