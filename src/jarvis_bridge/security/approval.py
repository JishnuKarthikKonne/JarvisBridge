"""Per-action risk classification and approval gate for JarvisBridge.

Policy:
- READ: allowed immediately.
- MUTATE_LOW: preview-only by default; executing requires explicit approval of that preview.
- HIGH_RISK (send/delete/pay): hard-blocked until Jishn approves that exact action ticket.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from jarvis_bridge.logging import redact_value


class RiskTier(str, Enum):
    """Risk classification for every bridge tool invocation."""

    READ = "READ"
    MUTATE_LOW = "MUTATE_LOW"
    HIGH_RISK = "HIGH_RISK"


class ApprovalStatus(str, Enum):
    """Lifecycle states of an action / approval ticket."""

    ALLOWED = "allowed"
    PREVIEW_ONLY = "preview_only"
    BLOCKED_PENDING_APPROVAL = "blocked_pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CONSUMED = "consumed"


class ApprovalRequiredError(PermissionError):
    """Raised when a protected action is attempted without valid explicit approval."""


def compute_payload_hash(adapter: str, action: str, params: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash binding an approval to exact parameters."""
    canonical = json.dumps(
        {"adapter": adapter, "action": action, "params": params},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class ApprovalTicket:
    """Single-use pending/decided approval record bound to a payload hash."""

    approval_id: str
    adapter: str
    action: str
    risk_tier: RiskTier
    summary: str
    preview: dict[str, Any]
    payload_hash: str
    status: ApprovalStatus
    created_at: datetime
    expires_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    rejection_reason: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "adapter": self.adapter,
            "action": self.action,
            "risk_tier": self.risk_tier.value,
            "summary": self.summary,
            "preview": redact_value(self.preview),
            "payload_hash": self.payload_hash,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "decided_by": self.decided_by,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "rejection_reason": self.rejection_reason,
        }


@dataclass(frozen=True)
class ApprovalDecision:
    """Result of evaluating an action against the ApprovalGate."""

    allowed: bool
    status: ApprovalStatus
    risk_tier: RiskTier
    message: str
    ticket: ApprovalTicket | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "allowed": self.allowed,
            "status": self.status.value,
            "risk_tier": self.risk_tier.value,
            "message": self.message,
        }
        if self.ticket is not None:
            data["ticket"] = self.ticket.to_public_dict()
        return data


class ApprovalGate:
    """Thread-safe in-memory per-action approval state machine."""

    def __init__(self, *, ttl_seconds: int = 300, max_pending: int = 100) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_pending = max_pending
        self._lock = threading.Lock()
        self._tickets: dict[str, ApprovalTicket] = {}

    def _now(self) -> datetime:
        return datetime.now(tz=UTC)

    def _expire_if_needed(self, ticket: ApprovalTicket, now: datetime) -> None:
        if ticket.status in (
            ApprovalStatus.PREVIEW_ONLY,
            ApprovalStatus.BLOCKED_PENDING_APPROVAL,
            ApprovalStatus.APPROVED,
        ) and now >= ticket.expires_at:
            ticket.status = ApprovalStatus.EXPIRED

    def _prune_old_locked(self, now: datetime) -> None:
        for ticket in self._tickets.values():
            self._expire_if_needed(ticket, now)
        if len(self._tickets) <= self.max_pending:
            return
        ordered = sorted(self._tickets.values(), key=lambda t: t.created_at)
        overflow = len(self._tickets) - self.max_pending
        for ticket in ordered[:overflow]:
            self._tickets.pop(ticket.approval_id, None)

    def evaluate(
        self,
        *,
        adapter: str,
        action: str,
        risk_tier: RiskTier,
        params: dict[str, Any],
        summary: str,
        preview: dict[str, Any] | None = None,
    ) -> ApprovalDecision:
        """Evaluate whether an action may execute immediately or requires preview/approval."""
        if risk_tier is RiskTier.READ:
            return ApprovalDecision(
                allowed=True,
                status=ApprovalStatus.ALLOWED,
                risk_tier=risk_tier,
                message="READ action permitted.",
            )

        now = self._now()
        payload_hash = compute_payload_hash(adapter, action, params)
        initial_status = (
            ApprovalStatus.PREVIEW_ONLY
            if risk_tier is RiskTier.MUTATE_LOW
            else ApprovalStatus.BLOCKED_PENDING_APPROVAL
        )
        ticket = ApprovalTicket(
            approval_id=str(uuid.uuid4()),
            adapter=adapter,
            action=action,
            risk_tier=risk_tier,
            summary=summary,
            preview=dict(redact_value(preview if preview is not None else params)),
            payload_hash=payload_hash,
            status=initial_status,
            created_at=now,
            expires_at=now + timedelta(seconds=self.ttl_seconds),
        )

        with self._lock:
            self._prune_old_locked(now)
            self._tickets[ticket.approval_id] = ticket

        if risk_tier is RiskTier.MUTATE_LOW:
            return ApprovalDecision(
                allowed=False,
                status=ApprovalStatus.PREVIEW_ONLY,
                risk_tier=risk_tier,
                message=(
                    "MUTATE_LOW action is preview-only by default. "
                    "Approve this exact approval_id + payload_hash to commit."
                ),
                ticket=ticket,
            )

        return ApprovalDecision(
            allowed=False,
            status=ApprovalStatus.BLOCKED_PENDING_APPROVAL,
            risk_tier=risk_tier,
            message=(
                "HIGH_RISK action blocked until Jishn explicitly approves this exact "
                "approval_id and payload_hash."
            ),
            ticket=ticket,
        )

    def get_ticket(self, approval_id: str) -> ApprovalTicket | None:
        with self._lock:
            ticket = self._tickets.get(approval_id)
            if ticket is not None:
                self._expire_if_needed(ticket, self._now())
            return ticket

    def list_tickets(self, *, status: ApprovalStatus | None = None) -> list[ApprovalTicket]:
        now = self._now()
        with self._lock:
            result: list[ApprovalTicket] = []
            for ticket in self._tickets.values():
                self._expire_if_needed(ticket, now)
                if status is None or ticket.status is status:
                    result.append(ticket)
            return sorted(result, key=lambda t: t.created_at, reverse=True)

    def pending_count(self) -> int:
        now = self._now()
        with self._lock:
            count = 0
            for ticket in self._tickets.values():
                self._expire_if_needed(ticket, now)
                if ticket.status in (
                    ApprovalStatus.PREVIEW_ONLY,
                    ApprovalStatus.BLOCKED_PENDING_APPROVAL,
                ):
                    count += 1
            return count

    def approve(
        self,
        approval_id: str,
        *,
        expected_hash: str,
        approver: str = "jishn",
    ) -> ApprovalTicket:
        """Explicitly approve a pending or preview ticket matching expected_hash."""
        now = self._now()
        with self._lock:
            ticket = self._tickets.get(approval_id)
            if ticket is None:
                raise ApprovalRequiredError(f"Unknown approval_id '{approval_id}'.")
            self._expire_if_needed(ticket, now)
            if ticket.status is ApprovalStatus.EXPIRED:
                raise ApprovalRequiredError(f"Approval ticket '{approval_id}' has expired.")
            if ticket.status not in (
                ApprovalStatus.PREVIEW_ONLY,
                ApprovalStatus.BLOCKED_PENDING_APPROVAL,
            ):
                raise ApprovalRequiredError(
                    f"Approval ticket '{approval_id}' is in state '{ticket.status.value}'."
                )
            if ticket.payload_hash != expected_hash:
                raise ApprovalRequiredError(
                    "Payload hash mismatch: approval must match the exact action parameters."
                )
            ticket.status = ApprovalStatus.APPROVED
            ticket.decided_by = approver
            ticket.decided_at = now
            return ticket

    def reject(
        self,
        approval_id: str,
        *,
        reason: str = "Rejected by user",
        actor: str = "jishn",
    ) -> ApprovalTicket:
        """Reject a pending or preview ticket."""
        now = self._now()
        with self._lock:
            ticket = self._tickets.get(approval_id)
            if ticket is None:
                raise ApprovalRequiredError(f"Unknown approval_id '{approval_id}'.")
            self._expire_if_needed(ticket, now)
            if ticket.status in (ApprovalStatus.CONSUMED, ApprovalStatus.EXPIRED):
                raise ApprovalRequiredError(
                    f"Cannot reject ticket '{approval_id}' in state '{ticket.status.value}'."
                )
            ticket.status = ApprovalStatus.REJECTED
            ticket.decided_by = actor
            ticket.decided_at = now
            ticket.rejection_reason = reason
            return ticket

    def consume_approved(
        self,
        approval_id: str,
        *,
        adapter: str,
        action: str,
        params: dict[str, Any],
    ) -> ApprovalTicket:
        """Atomically verify and consume an APPROVED ticket for an exact payload."""
        now = self._now()
        expected_hash = compute_payload_hash(adapter, action, params)
        with self._lock:
            ticket = self._tickets.get(approval_id)
            if ticket is None:
                raise ApprovalRequiredError(f"Unknown approval_id '{approval_id}'.")
            self._expire_if_needed(ticket, now)
            if ticket.status is ApprovalStatus.EXPIRED:
                raise ApprovalRequiredError(f"Approval ticket '{approval_id}' has expired.")
            if ticket.status is not ApprovalStatus.APPROVED:
                raise ApprovalRequiredError(
                    f"Approval ticket '{approval_id}' is '{ticket.status.value}', not 'approved'."
                )
            if ticket.adapter != adapter or ticket.action != action:
                raise ApprovalRequiredError(
                    f"Approval ticket '{approval_id}' is bound to {ticket.adapter}.{ticket.action}."
                )
            if ticket.payload_hash != expected_hash:
                raise ApprovalRequiredError(
                    "Parameters changed since approval; re-approval is required."
                )
            ticket.status = ApprovalStatus.CONSUMED
            return ticket
