"""Safe Gmail adapter for JarvisBridge (Phase 1: read/search/draft + approval gate)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import httpx2

from jarvis_bridge.adapters.base import AdapterHealth
from jarvis_bridge.config import GmailConfig, ResilienceConfig
from jarvis_bridge.credentials import CredentialStore, CredentialTarget
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode, CircuitBreaker, RetryPolicy
from jarvis_bridge.security.approval import ApprovalGate, RiskTier


class GmailAdapterError(BridgeError):
    """Raised when a Gmail transport or adapter operation fails."""

    def __init__(
        self,
        message: str,
        *,
        code: BridgeErrorCode = BridgeErrorCode.TRANSPORT_UNAVAILABLE,
        retryable: bool = False,
    ) -> None:
        super().__init__(code, message, retryable=retryable)


class GmailPhase1SafetyError(PermissionError):
    """Raised when live send/delete is attempted during Phase 1."""


class GmailTransport(Protocol):
    """Transport abstraction for Gmail (CLI, OAuth REST, or Mock)."""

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


class GmailCliTransport:
    """Wraps the official `gmail` CLI safely.

    Always sets AGY_UNATTENDED=1 so the CLI hard-blocks outbound send commands.
    """

    transport_name = "cli"
    is_live = True

    def __init__(
        self,
        config: GmailConfig,
        credential_store: CredentialStore | None = None,
        *,
        namespace: str = "JarvisBridge",
    ) -> None:
        self.config = config
        self.credential_store = credential_store
        self.target = CredentialTarget(
            adapter="gmail",
            account=config.account,
            namespace=namespace,
        )

    @staticmethod
    def _candidate_cli_paths(explicit_path: str | None) -> list[Path]:
        candidates: list[Path] = []
        if explicit_path:
            candidates.append(Path(os.path.expandvars(explicit_path)).expanduser())
        home = Path.home()
        local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        app_data = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        candidates.extend(
            [
                home / ".gemini" / "antigravity" / "plugin_bin" / "gmail" / "gmail.exe",
                app_data / "npm" / "gmail.cmd",
                home / ".local" / "bin" / "gmail.exe",
                home / "scoop" / "shims" / "gmail.exe",
                local_app / "Programs" / "gmail" / "gmail.exe",
            ]
        )
        return candidates

    def _find_cli(self) -> str | None:
        if self.config.cli_path:
            explicit = Path(os.path.expandvars(self.config.cli_path)).expanduser()
            if explicit.is_file():
                return str(explicit)
        on_path = shutil.which("gmail")
        if on_path:
            return on_path
        for candidate in self._candidate_cli_paths(None):
            if candidate.is_file():
                return str(candidate)
        return None

    def _run_cli(self, args: list[str], *, timeout_s: float | None = None) -> str:
        exe = self._find_cli()
        if not exe:
            raise GmailAdapterError(
                "Official 'gmail' CLI executable not found on PATH or standard install dirs.",
                code=BridgeErrorCode.TRANSPORT_UNAVAILABLE,
            )

        env = os.environ.copy()
        # Hard-block CLI send/reply/forward at process level.
        env["AGY_UNATTENDED"] = "1"
        if self.config.account and self.config.account != "default":
            env["AGY_ACCOUNT"] = self.config.account

        if not env.get("GCLI_ACCESS_TOKEN") and self.credential_store is not None:
            info = self.credential_store.backend_info()
            if info.get("mutating_ops_enabled") and self.credential_store.has_secret(self.target):
                token = self.credential_store.get_secret(self.target)
                if token:
                    env["GCLI_ACCESS_TOKEN"] = token

        run_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = subprocess.run(
            [exe, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s if timeout_s is not None else self.config.cli_timeout_s,
            env=env,
            check=False,
            **run_kwargs,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "unknown CLI error").strip()
            lowered = err.lower()
            if "no credentials found" in lowered or "needs authentication" in lowered:
                raise GmailAdapterError(
                    f"gmail CLI authentication missing: {err}",
                    code=BridgeErrorCode.AUTH_MISSING,
                    retryable=False,
                )
            raise GmailAdapterError(f"gmail CLI exited with {proc.returncode}: {err}")
        return proc.stdout

    def _run_cli_json(self, args: list[str]) -> Any:
        raw = self._run_cli(args)
        text = raw.strip()
        if not text:
            return []
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise GmailAdapterError(f"Expected JSON from gmail CLI: {exc}") from exc

    def health_check(self) -> AdapterHealth:
        exe = self._find_cli()
        if not exe:
            return AdapterHealth(
                name="gmail",
                ok=False,
                transport=self.transport_name,
                detail="Official 'gmail' CLI not found on PATH.",
            )
        try:
            version_out = self._run_cli(["--version"], timeout_s=min(self.config.cli_timeout_s, 3.0)).strip()
            return AdapterHealth(
                name="gmail",
                ok=True,
                transport=self.transport_name,
                detail=f"cli_ready ({version_out}) at {exe}",
            )
        except (GmailAdapterError, subprocess.SubprocessError, OSError) as exc:
            return AdapterHealth(
                name="gmail",
                ok=False,
                transport=self.transport_name,
                detail=str(exc),
            )

    def search_messages(self, query: str, max_results: int) -> list[dict[str, Any]]:
        args = ["readonly", "search", "--max", str(max_results), "--json"]
        if query:
            args.extend(["--", query])
        data = self._run_cli_json(args)
        if isinstance(data, dict) and "messages" in data:
            return list(data["messages"])
        return list(data) if isinstance(data, list) else [data]

    def list_messages(self, max_results: int) -> list[dict[str, Any]]:
        return self.search_messages("in:inbox", max_results=max_results)

    def read_message(self, message_id: str) -> dict[str, Any]:
        data = self._run_cli_json(["readonly", "get", message_id, "--json"])
        return data if isinstance(data, dict) else {"result": data}

    def list_drafts(self, max_results: int) -> list[dict[str, Any]]:
        data = self._run_cli_json(["readonly", "drafts", "--max", str(max_results), "--json"])
        if isinstance(data, dict) and "drafts" in data:
            return list(data["drafts"])
        return list(data) if isinstance(data, list) else [data]

    def create_draft(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        data = self._run_cli_json(
            [
                "mutate",
                "create-draft",
                "--to",
                to,
                "--subject",
                subject,
                "--body",
                body,
                "--json",
            ]
        )
        return data if isinstance(data, dict) else {"result": data}

    def send_message(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        _ = (to, subject, body)
        raise GmailPhase1SafetyError("Live Gmail send is disabled in Phase 1.")

    def delete_message(self, *, message_id: str) -> dict[str, Any]:
        _ = message_id
        raise GmailPhase1SafetyError("Live Gmail delete is disabled in Phase 1.")


class GmailOAuthRestTransport:
    """Direct Gmail REST transport using OAuth token from Windows Credential Manager."""

    transport_name = "oauth_rest"
    is_live = True
    base_url = "https://gmail.googleapis.com/gmail/v1/users/me"

    def __init__(
        self,
        config: GmailConfig,
        credential_store: CredentialStore,
        *,
        namespace: str = "JarvisBridge",
    ) -> None:
        self.config = config
        self.credential_store = credential_store
        self.target = CredentialTarget(
            adapter="gmail",
            account=config.account,
            namespace=namespace,
        )

    def _get_token(self) -> str:
        token = self.credential_store.get_secret(self.target)
        if not token:
            raise GmailAdapterError(
                f"No OAuth access token stored in Credential Manager for '{self.target}'."
            )
        return token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._get_token()}"}

    def health_check(self) -> AdapterHealth:
        present = self.credential_store.has_secret(self.target)
        return AdapterHealth(
            name="gmail",
            ok=present,
            transport=self.transport_name,
            detail=(
                f"Credential '{self.target}' present."
                if present
                else f"Missing credential '{self.target}' in Credential Manager."
            ),
        )

    def search_messages(self, query: str, max_results: int) -> list[dict[str, Any]]:
        with httpx2.Client(timeout=self.config.cli_timeout_s) as client:
            resp = client.get(
                f"{self.base_url}/messages",
                params={"q": query, "maxResults": max_results},
                headers=self._headers(),
            )
            resp.raise_for_status()
            return list(resp.json().get("messages", []))

    def list_messages(self, max_results: int) -> list[dict[str, Any]]:
        return self.search_messages("in:inbox", max_results=max_results)

    def read_message(self, message_id: str) -> dict[str, Any]:
        with httpx2.Client(timeout=self.config.cli_timeout_s) as client:
            resp = client.get(
                f"{self.base_url}/messages/{message_id}",
                params={"format": "full"},
                headers=self._headers(),
            )
            resp.raise_for_status()
            return dict(resp.json())

    def list_drafts(self, max_results: int) -> list[dict[str, Any]]:
        with httpx2.Client(timeout=self.config.cli_timeout_s) as client:
            resp = client.get(
                f"{self.base_url}/drafts",
                params={"maxResults": max_results},
                headers=self._headers(),
            )
            resp.raise_for_status()
            return list(resp.json().get("drafts", []))

    def create_draft(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        encoded = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        with httpx2.Client(timeout=self.config.cli_timeout_s) as client:
            resp = client.post(
                f"{self.base_url}/drafts",
                json={"message": {"raw": encoded}},
                headers=self._headers(),
            )
            resp.raise_for_status()
            return dict(resp.json())

    def send_message(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        _ = (to, subject, body)
        raise GmailPhase1SafetyError("Live Gmail send is disabled in Phase 1.")

    def delete_message(self, *, message_id: str) -> dict[str, Any]:
        _ = message_id
        raise GmailPhase1SafetyError("Live Gmail delete is disabled in Phase 1.")


@dataclass
class MockGmailTransport:
    """In-memory deterministic Gmail transport for Phase 1 unit tests."""

    transport_name: str = "mock"
    is_live: bool = False
    messages: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "id": "msg-1",
                "threadId": "thr-1",
                "from": "alice@example.com",
                "subject": "Quarterly review",
                "snippet": "Please check the Q4 notes.",
                "body": "Hi Jishn, please check the Q4 notes.",
            },
            {
                "id": "msg-2",
                "threadId": "thr-2",
                "from": "billing@example.com",
                "subject": "Receipt #102",
                "snippet": "Your receipt is attached.",
                "body": "Receipt #102 for $19.00.",
            },
        ]
    )
    drafts: list[dict[str, Any]] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    def health_check(self) -> AdapterHealth:
        return AdapterHealth(
            name="gmail",
            ok=True,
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
            or q in m.get("body", "").lower()
        ]
        return hits[:max_results]

    def list_messages(self, max_results: int) -> list[dict[str, Any]]:
        return self.messages[:max_results]

    def read_message(self, message_id: str) -> dict[str, Any]:
        for msg in self.messages:
            if msg["id"] == message_id:
                return dict(msg)
        raise GmailAdapterError(f"Message '{message_id}' not found.")

    def list_drafts(self, max_results: int) -> list[dict[str, Any]]:
        return self.drafts[:max_results]

    def create_draft(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        draft = {
            "id": f"draft-{len(self.drafts) + 1}",
            "to": to,
            "subject": subject,
            "body": body,
        }
        self.drafts.append(draft)
        return dict(draft)

    def send_message(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        record = {"id": f"sent-{len(self.sent) + 1}", "to": to, "subject": subject, "body": body}
        self.sent.append(record)
        return dict(record)

    def delete_message(self, *, message_id: str) -> dict[str, Any]:
        self.messages = [m for m in self.messages if m["id"] != message_id]
        self.deleted.append(message_id)
        return {"deleted": True, "message_id": message_id}


class GmailAdapter:
    """Safe Gmail adapter enforcing READ / MUTATE_LOW / HIGH_RISK policy."""

    name = "gmail"

    def __init__(
        self,
        *,
        config: GmailConfig,
        transport: GmailTransport,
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
                detail="Gmail adapter disabled in config.",
            )
        health = self.transport.health_check()
        cb_status = self.circuit_breaker.status()
        return AdapterHealth(
            name=health.name,
            ok=health.ok and cb_status["state"] != "open",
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
            summary=f"Search Gmail messages matching '{query}'",
        )
        items = self.transport.search_messages(query, limit)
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
            summary=f"List up to {limit} Gmail inbox messages",
        )
        items = self.transport.list_messages(limit)
        return {
            "status": decision.status.value,
            "risk_tier": decision.risk_tier.value,
            "count": len(items),
            "messages": items,
        }

    def read_message(self, message_id: str) -> dict[str, Any]:
        cleaned_id = message_id.strip()
        if not cleaned_id:
            raise ValueError("message_id cannot be empty.")
        decision = self.approval_gate.evaluate(
            adapter=self.name,
            action="read",
            risk_tier=RiskTier.READ,
            params={"message_id": cleaned_id},
            summary=f"Read Gmail message '{cleaned_id}'",
        )
        msg = self.transport.read_message(cleaned_id)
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
            summary=f"List up to {limit} Gmail drafts",
        )
        items = self.transport.list_drafts(limit)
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
            raise ValueError("Recipient 'to' cannot be empty.")

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="create_draft",
                risk_tier=RiskTier.MUTATE_LOW,
                params=params,
                summary=f"Create Gmail draft to {params['to']} (subject: {subject})",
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
        created = self.transport.create_draft(**params)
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
            raise ValueError("Recipient 'to' cannot be empty.")

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="send",
                risk_tier=RiskTier.HIGH_RISK,
                params=params,
                summary=f"SEND email to {params['to']} (subject: {subject})",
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
        result = self.transport.send_message(**params)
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
        cleaned_id = message_id.strip()
        if not cleaned_id:
            raise ValueError("message_id cannot be empty.")
        params = {"message_id": cleaned_id}

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="delete",
                risk_tier=RiskTier.HIGH_RISK,
                params=params,
                summary=f"DELETE Gmail message '{cleaned_id}'",
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="delete",
            params=params,
        )
        result = self.transport.delete_message(**params)
        return {
            "status": "deleted",
            "risk_tier": RiskTier.HIGH_RISK.value,
            "approval_id": approval_id,
            "result": result,
        }


def build_gmail_adapter(
    *,
    config: GmailConfig,
    credential_store: CredentialStore,
    approval_gate: ApprovalGate,
    namespace: str = "JarvisBridge",
    resilience_config: ResilienceConfig | None = None,
) -> GmailAdapter:
    """Instantiate GmailAdapter using configured transport."""
    transport: GmailTransport
    if config.transport == "mock":
        transport = MockGmailTransport()
    elif config.transport == "oauth_rest":
        transport = GmailOAuthRestTransport(
            config=config,
            credential_store=credential_store,
            namespace=namespace,
        )
    else:
        transport = GmailCliTransport(
            config=config,
            credential_store=credential_store,
            namespace=namespace,
        )
    return GmailAdapter(
        config=config,
        transport=transport,
        approval_gate=approval_gate,
        resilience_config=resilience_config,
    )
