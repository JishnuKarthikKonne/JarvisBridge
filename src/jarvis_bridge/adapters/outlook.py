"""Safe Outlook adapter for JarvisBridge (Microsoft Graph REST + Mock)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx2

from jarvis_bridge.adapters.base import AdapterHealth
from jarvis_bridge.config import OutlookConfig, ResilienceConfig
from jarvis_bridge.credentials import CredentialStore, CredentialTarget
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode, CircuitBreaker, RetryPolicy
from jarvis_bridge.security.approval import ApprovalGate, RiskTier


class OutlookTransport(Protocol):
    """Transport abstraction for Outlook."""

    transport_name: str
    is_live: bool

    def health_check(self) -> AdapterHealth: ...

    def search_messages(self, query: str, max_results: int) -> list[dict[str, Any]]: ...

    def list_messages(self, max_results: int) -> list[dict[str, Any]]: ...

    def read_message(self, message_id: str) -> dict[str, Any]: ...

    def list_drafts(self, max_results: int) -> list[dict[str, Any]]: ...

    def create_draft(self, *, to: str, subject: str, body: str) -> dict[str, Any]: ...

    def send_message(self, *, to: str, subject: str, body: str) -> dict[str, Any]: ...

    def delete_message(self, *, message_id: str) -> dict[str, Any]: ...


def _map_http_error(exc: httpx2.HTTPStatusError) -> BridgeError:
    status = exc.response.status_code
    if status == 401:
        return BridgeError(
            BridgeErrorCode.AUTH_EXPIRED,
            "Outlook OAuth token expired or invalid.",
            retryable=False,
            detail={"http_status": status},
        )
    if status == 404:
        return BridgeError(
            BridgeErrorCode.NOT_FOUND,
            "Requested Outlook message was not found.",
            retryable=False,
            detail={"http_status": status},
        )
    if status == 429:
        return BridgeError(
            BridgeErrorCode.RATE_LIMITED,
            "Microsoft Graph rate limit exceeded.",
            retryable=True,
            detail={"http_status": status},
        )
    if status >= 500:
        return BridgeError(
            BridgeErrorCode.TRANSPORT_UNAVAILABLE,
            f"Microsoft Graph server error ({status}).",
            retryable=True,
            detail={"http_status": status},
        )
    return BridgeError(
        BridgeErrorCode.INVALID_INPUT,
        f"Microsoft Graph rejected request ({status}).",
        retryable=False,
        detail={"http_status": status},
    )


class OutlookGraphTransport:
    """Microsoft Graph REST transport backed by Windows Credential Manager."""

    transport_name = "graph_rest"
    is_live = True
    base_url = "https://graph.microsoft.com/v1.0/me"

    def __init__(
        self,
        config: OutlookConfig,
        credential_store: CredentialStore,
        *,
        namespace: str = "JarvisBridge",
    ) -> None:
        self.config = config
        self.credential_store = credential_store
        self.target = CredentialTarget(
            adapter="outlook",
            account=config.account,
            namespace=namespace,
        )

    def _get_token(self) -> str:
        token = self.credential_store.get_secret(self.target)
        if not token:
            raise BridgeError(
                BridgeErrorCode.AUTH_MISSING,
                f"No OAuth access token stored in Credential Manager for '{self.target}'.",
                retryable=False,
            )
        return token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._get_token()}",
            "Content-Type": "application/json",
        }

    def health_check(self) -> AdapterHealth:
        present = self.credential_store.has_secret(self.target)
        if not present:
            return AdapterHealth(
                name="outlook",
                ok=True,
                configured=False,
                status="unconfigured",
                transport=self.transport_name,
                detail=f"AUTH_MISSING: Store OAuth token at '{self.target}' to enable live Outlook.",
            )
        return AdapterHealth(
            name="outlook",
            ok=True,
            configured=True,
            status="ready",
            transport=self.transport_name,
            detail=f"Credential '{self.target}' present.",
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            with httpx2.Client(timeout=self.config.timeout_s) as client:
                resp = client.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=self._headers(),
                    **kwargs,
                )
                resp.raise_for_status()
                return dict(resp.json()) if resp.content else {}
        except httpx2.TimeoutException as exc:
            raise BridgeError(
                BridgeErrorCode.UPSTREAM_TIMEOUT,
                f"Outlook Graph request timed out: {exc}",
                retryable=True,
            ) from exc
        except httpx2.ConnectError as exc:
            raise BridgeError(
                BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                f"Outlook Graph connection failed: {exc}",
                retryable=True,
            ) from exc
        except httpx2.HTTPStatusError as exc:
            raise _map_http_error(exc) from exc

    def search_messages(self, query: str, max_results: int) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/messages",
            params={"$search": f'"{query}"', "$top": max_results},
        )
        return list(data.get("value", []))

    def list_messages(self, max_results: int) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/mailFolders/inbox/messages",
            params={"$top": max_results},
        )
        return list(data.get("value", []))

    def read_message(self, message_id: str) -> dict[str, Any]:
        return self._request("GET", f"/messages/{message_id}")

    def list_drafts(self, max_results: int) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/mailFolders/drafts/messages",
            params={"$top": max_results},
        )
        return list(data.get("value", []))

    def create_draft(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        payload = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": [{"emailAddress": {"address": to}}],
        }
        return self._request("POST", "/messages", json=payload)

    def send_message(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        payload = {
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": [{"emailAddress": {"address": to}}],
            },
            "saveToSentItems": True,
        }
        return self._request("POST", "/sendMail", json=payload)

    def delete_message(self, *, message_id: str) -> dict[str, Any]:
        self._request("DELETE", f"/messages/{message_id}")
        return {"deleted": True, "message_id": message_id}


@dataclass
class MockOutlookTransport:
    """Deterministic in-memory Outlook transport for unit tests."""

    transport_name: str = "mock"
    is_live: bool = False
    messages: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "id": "olk-1",
                "from": "manager@contoso.com",
                "subject": "Sprint sync",
                "bodyPreview": "Agenda for Thursday.",
                "body": {"content": "Please review the sprint board before Thursday."},
            },
            {
                "id": "olk-2",
                "from": "calendar@contoso.com",
                "subject": "Design review invite",
                "bodyPreview": "Room 4B at 15:00.",
                "body": {"content": "Design review moved to Room 4B at 15:00."},
            },
        ]
    )
    drafts: list[dict[str, Any]] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    def health_check(self) -> AdapterHealth:
        return AdapterHealth(
            name="outlook",
            ok=True,
            configured=True,
            status="ready",
            transport=self.transport_name,
            detail=f"mock_ready ({len(self.messages)} messages)",
        )

    def search_messages(self, query: str, max_results: int) -> list[dict[str, Any]]:
        q = query.strip().lower()
        hits = [
            m
            for m in self.messages
            if not q
            or q in m.get("subject", "").lower()
            or q in m.get("from", "").lower()
            or q in m.get("body", {}).get("content", "").lower()
        ]
        return hits[:max_results]

    def list_messages(self, max_results: int) -> list[dict[str, Any]]:
        return self.messages[:max_results]

    def read_message(self, message_id: str) -> dict[str, Any]:
        for msg in self.messages:
            if msg["id"] == message_id:
                return dict(msg)
        raise BridgeError(
            BridgeErrorCode.NOT_FOUND,
            f"Outlook message '{message_id}' not found.",
        )

    def list_drafts(self, max_results: int) -> list[dict[str, Any]]:
        return self.drafts[:max_results]

    def create_draft(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        draft = {
            "id": f"olk-draft-{len(self.drafts) + 1}",
            "to": to,
            "subject": subject,
            "body": body,
        }
        self.drafts.append(draft)
        return dict(draft)

    def send_message(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        sent_rec = {
            "id": f"olk-sent-{len(self.sent) + 1}",
            "to": to,
            "subject": subject,
            "body": body,
        }
        self.sent.append(sent_rec)
        return dict(sent_rec)

    def delete_message(self, *, message_id: str) -> dict[str, Any]:
        self.messages = [m for m in self.messages if m["id"] != message_id]
        self.deleted.append(message_id)
        return {"deleted": True, "message_id": message_id}


class OutlookAdapter:
    """Approval-gated Outlook adapter with retry/backoff and circuit breaker."""

    name = "outlook"

    def __init__(
        self,
        *,
        config: OutlookConfig,
        transport: OutlookTransport,
        approval_gate: ApprovalGate,
        resilience_config: ResilienceConfig | None = None,
    ) -> None:
        self.config = config
        self.transport = transport
        self.approval_gate = approval_gate
        r_cfg = resilience_config or ResilienceConfig()
        self.retry_policy = RetryPolicy(
            max_attempts=r_cfg.max_attempts,
            base_delay_s=r_cfg.base_delay_s,
            max_delay_s=r_cfg.max_delay_s,
        )
        self.circuit_breaker = CircuitBreaker(
            self.name,
            failure_threshold=r_cfg.failure_threshold,
            recovery_timeout_s=r_cfg.recovery_timeout_s,
        )

    def _cap(self, max_results: int) -> int:
        return max(1, min(int(max_results), self.config.max_results_cap))

    def health_check(self) -> AdapterHealth:
        if not self.config.enabled:
            return AdapterHealth(
                name=self.name,
                ok=False,
                configured=False,
                status="disabled",
                transport=self.transport.transport_name,
                detail="Outlook adapter disabled in config.",
            )
        health = self.transport.health_check()
        cb_status = self.circuit_breaker.status()
        is_ok = health.ok and cb_status["state"] != "open"
        return AdapterHealth(
            name=health.name,
            ok=is_ok,
            configured=health.configured,
            status="circuit_open" if cb_status["state"] == "open" else health.status,
            transport=health.transport,
            detail=health.detail,
            circuit_breaker=cb_status,
        )

    def search(self, query: str, *, max_results: int = 10) -> dict[str, Any]:
        limit = self._cap(max_results)
        decision = self.approval_gate.evaluate(
            adapter=self.name,
            action="search",
            risk_tier=RiskTier.READ,
            params={"query": query, "max_results": limit},
            summary=f"Search Outlook messages matching '{query}'",
        )
        items = self.circuit_breaker.call(
            lambda: self.transport.search_messages(query, limit),
            retry_policy=self.retry_policy,
        )
        return {
            "status": decision.status.value,
            "risk_tier": decision.risk_tier.value,
            "count": len(items),
            "messages": items,
        }

    def list_messages(self, *, max_results: int = 10) -> dict[str, Any]:
        limit = self._cap(max_results)
        decision = self.approval_gate.evaluate(
            adapter=self.name,
            action="list",
            risk_tier=RiskTier.READ,
            params={"max_results": limit},
            summary=f"List up to {limit} Outlook inbox messages",
        )
        items = self.circuit_breaker.call(
            lambda: self.transport.list_messages(limit),
            retry_policy=self.retry_policy,
        )
        return {
            "status": decision.status.value,
            "risk_tier": decision.risk_tier.value,
            "count": len(items),
            "messages": items,
        }

    def read_message(self, message_id: str) -> dict[str, Any]:
        cleaned = message_id.strip()
        if not cleaned:
            raise BridgeError(BridgeErrorCode.INVALID_INPUT, "message_id cannot be empty.")
        decision = self.approval_gate.evaluate(
            adapter=self.name,
            action="read",
            risk_tier=RiskTier.READ,
            params={"message_id": cleaned},
            summary=f"Read Outlook message '{cleaned}'",
        )
        msg = self.circuit_breaker.call(
            lambda: self.transport.read_message(cleaned),
            retry_policy=self.retry_policy,
        )
        return {
            "status": decision.status.value,
            "risk_tier": decision.risk_tier.value,
            "message": msg,
        }

    def list_drafts(self, *, max_results: int = 10) -> dict[str, Any]:
        limit = self._cap(max_results)
        decision = self.approval_gate.evaluate(
            adapter=self.name,
            action="list_drafts",
            risk_tier=RiskTier.READ,
            params={"max_results": limit},
            summary=f"List up to {limit} Outlook drafts",
        )
        items = self.circuit_breaker.call(
            lambda: self.transport.list_drafts(limit),
            retry_policy=self.retry_policy,
        )
        return {
            "status": decision.status.value,
            "risk_tier": decision.risk_tier.value,
            "count": len(items),
            "drafts": items,
        }

    def create_draft(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        params = {"to": to.strip(), "subject": subject, "body": body}
        if not params["to"]:
            raise BridgeError(BridgeErrorCode.INVALID_INPUT, "Recipient 'to' cannot be empty.")

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="create_draft",
                risk_tier=RiskTier.MUTATE_LOW,
                params=params,
                summary=f"Create Outlook draft to {params['to']} (subject: {subject})",
                preview={
                    "to": params["to"],
                    "subject": subject,
                    "body_preview": body[:200],
                    "body_length": len(body),
                },
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="create_draft",
            params=params,
        )
        created = self.circuit_breaker.call(
            lambda: self.transport.create_draft(**params),
            retry_policy=self.retry_policy,
        )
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
        subject: str,
        body: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        params = {"to": to.strip(), "subject": subject, "body": body}
        if not params["to"]:
            raise BridgeError(BridgeErrorCode.INVALID_INPUT, "Recipient 'to' cannot be empty.")

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="send",
                risk_tier=RiskTier.HIGH_RISK,
                params=params,
                summary=f"SEND Outlook email to {params['to']} (subject: {subject})",
                preview={
                    "to": params["to"],
                    "subject": subject,
                    "body_preview": body[:200],
                    "body_length": len(body),
                },
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="send",
            params=params,
        )
        result = self.circuit_breaker.call(
            lambda: self.transport.send_message(**params),
            retry_policy=self.retry_policy,
        )
        return {
            "status": "sent",
            "risk_tier": RiskTier.HIGH_RISK.value,
            "approval_id": approval_id,
            "result": result,
        }

    def delete_message(
        self,
        *,
        message_id: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned = message_id.strip()
        if not cleaned:
            raise BridgeError(BridgeErrorCode.INVALID_INPUT, "message_id cannot be empty.")
        params = {"message_id": cleaned}

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="delete",
                risk_tier=RiskTier.HIGH_RISK,
                params=params,
                summary=f"DELETE Outlook message '{cleaned}'",
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="delete",
            params=params,
        )
        result = self.circuit_breaker.call(
            lambda: self.transport.delete_message(**params),
            retry_policy=self.retry_policy,
        )
        return {
            "status": "deleted",
            "risk_tier": RiskTier.HIGH_RISK.value,
            "approval_id": approval_id,
            "result": result,
        }


def build_outlook_adapter(
    *,
    config: OutlookConfig,
    credential_store: CredentialStore,
    approval_gate: ApprovalGate,
    namespace: str = "JarvisBridge",
    resilience_config: ResilienceConfig | None = None,
) -> OutlookAdapter:
    """Instantiate OutlookAdapter from configuration."""
    transport: OutlookTransport = (
        MockOutlookTransport()
        if config.transport == "mock"
        else OutlookGraphTransport(
            config=config,
            credential_store=credential_store,
            namespace=namespace,
        )
    )
    return OutlookAdapter(
        config=config,
        transport=transport,
        approval_gate=approval_gate,
        resilience_config=resilience_config,
    )
