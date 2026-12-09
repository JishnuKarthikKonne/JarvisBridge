"""Windows Credential Manager store stub and safe credential interface (Phase 0)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import keyring
from keyring.backend import KeyringBackend

from jarvis_bridge.config import CredentialsConfig


class CredentialError(RuntimeError):
    """Base error for credential store operations."""


class CredentialStubError(CredentialError):
    """Raised when a mutating/live operation is invoked on the Phase 0 stub."""


@dataclass(frozen=True)
class CredentialTarget:
    """Validated credential target scoped strictly to JarvisBridge."""

    adapter: str
    account: str = "default"
    namespace: str = "JarvisBridge"

    def __post_init__(self) -> None:
        if not self.namespace.startswith("JarvisBridge"):
            raise ValueError("Credential namespace must start with 'JarvisBridge'.")
        if not self.adapter or any(ch.isspace() or ch in "/\\" for ch in self.adapter):
            raise ValueError(f"Invalid adapter name '{self.adapter}'.")
        if not self.account or any(ch.isspace() or ch in "/\\" for ch in self.account):
            raise ValueError(f"Invalid account name '{self.account}'.")

    @property
    def service_name(self) -> str:
        return f"{self.namespace}/{self.adapter}"

    def __str__(self) -> str:
        return f"{self.service_name}:{self.account}"


@dataclass(frozen=True)
class CredentialMetadata:
    """Non-secret metadata describing a credential slot."""

    target: str
    backend: str
    present: bool
    stubbed: bool

    def __repr__(self) -> str:
        return (
            f"CredentialMetadata(target={self.target!r}, backend={self.backend!r}, "
            f"present={self.present!r}, stubbed={self.stubbed!r})"
        )


class CredentialStore(Protocol):
    """Interface for credential storage backends."""

    def backend_info(self) -> dict[str, object]:
        """Return non-secret status metadata about the credential backend."""
        ...

    def describe(self, target: CredentialTarget) -> CredentialMetadata:
        """Describe whether a credential exists without exposing secret material."""
        ...

    def has_secret(self, target: CredentialTarget) -> bool:
        """Return True if a secret exists for target."""
        ...

    def get_secret(self, target: CredentialTarget) -> str | None:
        """Retrieve a secret for target, or None if missing."""
        ...

    def set_secret(self, target: CredentialTarget, secret: str) -> None:
        """Store a secret for target."""
        ...

    def delete_secret(self, target: CredentialTarget) -> None:
        """Delete a secret for target."""
        ...


class WindowsCredentialStoreStub:
    """Phase 0 Windows Credential Manager stub.

    Checks whether the Windows Vault keyring backend is available without
    performing live OAuth flows or mutating Windows credentials in Phase 0.
    """

    def __init__(self, config: CredentialsConfig | None = None) -> None:
        self.config = config or CredentialsConfig()

    def _detect_win_vault(self) -> tuple[bool, str]:
        try:
            backend: KeyringBackend = keyring.get_keyring()
            backend_name = f"{backend.__class__.__module__}.{backend.__class__.__name__}"
            is_win_vault = "WinVaultKeyring" in backend.__class__.__name__
            return is_win_vault, backend_name
        except (RuntimeError, OSError, ImportError) as exc:  # pragma: no cover - defensive fallback
            return False, f"unavailable ({type(exc).__name__})"

    def backend_info(self) -> dict[str, object]:
        win_vault_active, backend_name = self._detect_win_vault()
        return {
            "mode": self.config.mode,
            "namespace": self.config.namespace,
            "backend": backend_name,
            "windows_vault_detected": win_vault_active,
            "mutating_ops_enabled": False,
        }

    def describe(self, target: CredentialTarget) -> CredentialMetadata:
        _, backend_name = self._detect_win_vault()
        return CredentialMetadata(
            target=str(target),
            backend=backend_name,
            present=False,
            stubbed=True,
        )

    def has_secret(self, target: CredentialTarget) -> bool:
        _ = target
        return False

    def get_secret(self, target: CredentialTarget) -> str | None:
        raise CredentialStubError(
            f"Credential retrieval for '{target}' is stubbed in Phase 0."
        )

    def set_secret(self, target: CredentialTarget, secret: str) -> None:
        _ = secret
        raise CredentialStubError(
            f"Credential writes for '{target}' are disabled in Phase 0 stub mode."
        )

    def delete_secret(self, target: CredentialTarget) -> None:
        raise CredentialStubError(
            f"Credential deletes for '{target}' are disabled in Phase 0 stub mode."
        )


class WindowsCredentialManagerStore:
    """Real Windows Credential Manager store scoped to JarvisBridge/* targets."""

    def __init__(self, config: CredentialsConfig | None = None) -> None:
        self.config = config or CredentialsConfig(mode="windows_vault")

    def _require_win_vault(self) -> KeyringBackend:
        backend: KeyringBackend = keyring.get_keyring()
        if "WinVaultKeyring" not in backend.__class__.__name__:
            raise CredentialError(
                f"Expected Windows Vault keyring backend, got {backend.__class__.__name__}."
            )
        return backend

    def backend_info(self) -> dict[str, object]:
        try:
            backend = keyring.get_keyring()
            backend_name = f"{backend.__class__.__module__}.{backend.__class__.__name__}"
            win_vault_active = "WinVaultKeyring" in backend.__class__.__name__
        except (RuntimeError, OSError, ImportError) as exc:  # pragma: no cover
            backend_name = f"unavailable ({type(exc).__name__})"
            win_vault_active = False

        return {
            "mode": self.config.mode,
            "namespace": self.config.namespace,
            "backend": backend_name,
            "windows_vault_detected": win_vault_active,
            "mutating_ops_enabled": True,
        }

    def describe(self, target: CredentialTarget) -> CredentialMetadata:
        backend = self._require_win_vault()
        secret = backend.get_password(target.service_name, target.account)
        return CredentialMetadata(
            target=str(target),
            backend=f"{backend.__class__.__module__}.{backend.__class__.__name__}",
            present=bool(secret),
            stubbed=False,
        )

    def has_secret(self, target: CredentialTarget) -> bool:
        return self.get_secret(target) is not None

    def get_secret(self, target: CredentialTarget) -> str | None:
        backend = self._require_win_vault()
        return backend.get_password(target.service_name, target.account)

    def set_secret(self, target: CredentialTarget, secret: str) -> None:
        if not secret:
            raise ValueError("Secret value cannot be empty.")
        backend = self._require_win_vault()
        backend.set_password(target.service_name, target.account, secret)

    def delete_secret(self, target: CredentialTarget) -> None:
        backend = self._require_win_vault()
        try:
            backend.delete_password(target.service_name, target.account)
        except keyring.errors.PasswordDeleteError:
            return


class InMemoryCredentialStore:
    """Deterministic non-persistent credential store for unit tests."""

    def __init__(self, namespace: str = "JarvisBridge") -> None:
        self.namespace = namespace
        self._secrets: dict[str, str] = {}

    def backend_info(self) -> dict[str, object]:
        return {
            "mode": "memory",
            "namespace": self.namespace,
            "backend": "InMemoryCredentialStore",
            "windows_vault_detected": False,
            "mutating_ops_enabled": True,
        }

    def describe(self, target: CredentialTarget) -> CredentialMetadata:
        key = str(target)
        return CredentialMetadata(
            target=key,
            backend="InMemoryCredentialStore",
            present=key in self._secrets,
            stubbed=False,
        )

    def has_secret(self, target: CredentialTarget) -> bool:
        return str(target) in self._secrets

    def get_secret(self, target: CredentialTarget) -> str | None:
        return self._secrets.get(str(target))

    def set_secret(self, target: CredentialTarget, secret: str) -> None:
        if not secret:
            raise ValueError("Secret value cannot be empty.")
        self._secrets[str(target)] = secret

    def delete_secret(self, target: CredentialTarget) -> None:
        self._secrets.pop(str(target), None)


def create_credential_store(config: CredentialsConfig) -> CredentialStore:
    """Instantiate the configured credential store."""
    if config.mode == "memory":
        return InMemoryCredentialStore(namespace=config.namespace)
    if config.mode == "windows_vault":
        return WindowsCredentialManagerStore(config=config)
    return WindowsCredentialStoreStub(config=config)
