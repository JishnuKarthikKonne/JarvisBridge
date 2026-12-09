"""Safe WhatsApp adapter skeleton (status/health + approval-gated drafts; no auto-send)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from jarvis_bridge.adapters.base import AdapterHealth
from jarvis_bridge.config import ResilienceConfig, WhatsAppConfig
from jarvis_bridge.credentials import CredentialStore, CredentialTarget
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode, CircuitBreaker
from jarvis_bridge.security.approval import ApprovalGate, RiskTier


class WhatsAppTransport(Protocol):
    """Transport abstraction for WhatsApp Business Cloud API skeleton or mock."""

    transport_name: str
    is_live: bool

    def health_check(self) -> AdapterHealth: ...

    def status(self) -> dict[str, Any]: ...

    def create_draft(self, *, to: str, body: str) -> dict[str, Any]: ...

    def send_message(self, *, to: str, body: str) -> dict[str, Any]: ...


class WhatsAppCloudTransport:
    """Skeleton Cloud API transport backed by Windows Credential Manager.

    Does not auto-send or execute live outbound WhatsApp messages.
    """

    transport_name = "cloud_api"
    is_live = True

    def __init__(
        self,
        config: WhatsAppConfig,
        credential_store: CredentialStore,
        *,
        namespace: str = "JarvisBridge",
    ) -> None:
        self.config = config
        self.credential_store = credential_store
        self.target = CredentialTarget(
            adapter="whatsapp",
            account=config.account,
            namespace=namespace,
        )
        self._drafts: list[dict[str, Any]] = []

    def health_check(self) -> AdapterHealth:
        has_token = self.credential_store.has_secret(self.target)
        has_phone_id = bool(self.config.phone_number_id.strip())
        if not (has_token and has_phone_id):
            return AdapterHealth(
                name="whatsapp",
                ok=True,
                configured=False,
                status="unconfigured",
                transport=self.transport_name,
                detail=(
                    f"AUTH_MISSING: Skeleton ready; store Cloud API token at '{self.target}' "
                    "and set phone_number_id to configure."
                ),
            )
        return AdapterHealth(
            name="whatsapp",
            ok=True,
            configured=True,
            status="ready",
            transport=self.transport_name,
            detail=f"Cloud API credentials present for '{self.target}' (draft-only skeleton).",
        )

    def status(self) -> dict[str, Any]:
        health = self.health_check()
        return {
            "adapter": "whatsapp",
            "transport": self.transport_name,
            "configured": health.configured,
            "auto_send_enabled": False,
            "draft_count": len(self._drafts),
            "detail": health.detail,
        }

    def create_draft(self, *, to: str, body: str) -> dict[str, Any]:
        draft = {
            "id": f"wa-draft-{len(self._drafts) + 1}",
            "to": to,
            "body": body,
            "status": "draft_saved_locally",
        }
        self._drafts.append(draft)
        return dict(draft)

    def send_message(self, *, to: str, body: str) -> dict[str, Any]:
        _ = (to, body)
        raise BridgeError(
            BridgeErrorCode.PHASE_CAP_BLOCKED,
            "WhatsApp live send is disabled in this draft-only skeleton; no auto-send allowed.",
            retryable=False,
        )


@dataclass
class MockWhatsAppTransport:
    """In-memory mock transport for WhatsApp skeleton unit tests."""

    transport_name: str = "mock"
    is_live: bool = False
    drafts: list[dict[str, Any]] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)

    def health_check(self) -> AdapterHealth:
        return AdapterHealth(
            name="whatsapp",
            ok=True,
            configured=True,
            status="ready",
            transport=self.transport_name,
            detail="mock_ready (no auto-send)",
        )

    def status(self) -> dict[str, Any]:
        return {
            "adapter": "whatsapp",
            "transport": self.transport_name,
            "configured": True,
            "auto_send_enabled": False,
            "draft_count": len(self.drafts),
        }

    def create_draft(self, *, to: str, body: str) -> dict[str, Any]:
        draft = {
            "id": f"wa-draft-{len(self.drafts) + 1}",
            "to": to,
            "body": body,
        }
        self.drafts.append(draft)
        return dict(draft)

    def send_message(self, *, to: str, body: str) -> dict[str, Any]:
        rec = {"id": f"wa-sent-{len(self.sent) + 1}", "to": to, "body": body}
        self.sent.append(rec)
        return dict(rec)


class WhatsAppAdapter:
    """WhatsApp skeleton enforcing status/health + approval-gated drafts (no auto-send)."""

    name = "whatsapp"

    def __init__(
        self,
        *,
        config: WhatsAppConfig,
        transport: WhatsAppTransport,
        approval_gate: ApprovalGate,
        resilience_config: ResilienceConfig | None = None,
    ) -> None:
        self.config = config
        self.transport = transport
        self.approval_gate = approval_gate
        r_cfg = resilience_config or ResilienceConfig()
        self.circuit_breaker = CircuitBreaker(
            self.name,
            failure_threshold=r_cfg.failure_threshold,
            recovery_timeout_s=r_cfg.recovery_timeout_s,
        )

    def health_check(self) -> AdapterHealth:
        if not self.config.enabled:
            return AdapterHealth(
                name=self.name,
                ok=False,
                configured=False,
                status="disabled",
                transport=self.transport.transport_name,
                detail="WhatsApp adapter disabled in config.",
            )
        health = self.transport.health_check()
        return AdapterHealth(
            name=health.name,
            ok=health.ok,
            configured=health.configured,
            status=health.status,
            transport=health.transport,
            detail=health.detail,
            circuit_breaker=self.circuit_breaker.status(),
        )

    def status(self) -> dict[str, Any]:
        decision = self.approval_gate.evaluate(
            adapter=self.name,
            action="status",
            risk_tier=RiskTier.READ,
            params={},
            summary="Check WhatsApp adapter status",
        )
        info = self.circuit_breaker.call(self.transport.status)
        return {
            "status": decision.status.value,
            "risk_tier": decision.risk_tier.value,
            "whatsapp": info,
        }

    def create_draft(
        self,
        *,
        to: str,
        body: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned_to = to.strip()
        if not cleaned_to or not body.strip():
            raise BridgeError(
                BridgeErrorCode.INVALID_INPUT,
                "Both recipient 'to' and non-empty 'body' are required.",
            )
        params = {"to": cleaned_to, "body": body}

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="create_draft",
                risk_tier=RiskTier.MUTATE_LOW,
                params=params,
                summary=f"Create WhatsApp message draft to {cleaned_to}",
                preview={"to": cleaned_to, "body_preview": body[:200], "body_length": len(body)},
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="create_draft",
            params=params,
        )
        created = self.circuit_breaker.call(lambda: self.transport.create_draft(**params))
        return {
            "status": "draft_created",
            "risk_tier": RiskTier.MUTATE_LOW.value,
            "approval_id": approval_id,
            "draft": created,
        }

    def send_message(
        self,
        *,
        to: str,
        body: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned_to = to.strip()
        if not cleaned_to or not body.strip():
            raise BridgeError(
                BridgeErrorCode.INVALID_INPUT,
                "Both recipient 'to' and non-empty 'body' are required.",
            )
        params = {"to": cleaned_to, "body": body}

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="send",
                risk_tier=RiskTier.HIGH_RISK,
                params=params,
                summary=f"SEND WhatsApp message to {cleaned_to} (no auto-send)",
                preview={"to": cleaned_to, "body_preview": body[:200], "body_length": len(body)},
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="send",
            params=params,
        )
        result = self.circuit_breaker.call(lambda: self.transport.send_message(**params))
        return {
            "status": "sent",
            "risk_tier": RiskTier.HIGH_RISK.value,
            "approval_id": approval_id,
            "result": result,
        }


def build_whatsapp_adapter(
    *,
    config: WhatsAppConfig,
    credential_store: CredentialStore,
    approval_gate: ApprovalGate,
    namespace: str = "JarvisBridge",
    resilience_config: ResilienceConfig | None = None,
) -> WhatsAppAdapter:
    """Instantiate WhatsAppAdapter from configuration."""
    transport: WhatsAppTransport = (
        MockWhatsAppTransport()
        if config.transport == "mock"
        else WhatsAppCloudTransport(
            config=config,
            credential_store=credential_store,
            namespace=namespace,
        )
    )
    return WhatsAppAdapter(
        config=config,
        transport=transport,
        approval_gate=approval_gate,
        resilience_config=resilience_config,
    )
