"""Tests for Windows Credential Manager store stub and test store."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from jarvis_bridge.config import CredentialsConfig
from jarvis_bridge.credentials import (
    CredentialStubError,
    CredentialTarget,
    InMemoryCredentialStore,
    WindowsCredentialManagerStore,
    WindowsCredentialStoreStub,
    create_credential_store,
)


def test_credential_target_requires_jarvis_bridge_namespace() -> None:
    target = CredentialTarget(adapter="gmail", account="personal")
    assert target.service_name == "JarvisBridge/gmail"
    assert str(target) == "JarvisBridge/gmail:personal"

    with pytest.raises(ValueError):
        CredentialTarget(adapter="gmail", namespace="Jarvis")


def test_windows_credential_stub_blocks_mutating_ops() -> None:
    store = WindowsCredentialStoreStub(CredentialsConfig(mode="stub"))
    target = CredentialTarget(adapter="gmail", account="default")

    info = store.backend_info()
    assert info["mode"] == "stub"
    assert info["mutating_ops_enabled"] is False

    meta = store.describe(target)
    assert meta.stubbed is True
    assert meta.present is False
    assert store.has_secret(target) is False

    with pytest.raises(CredentialStubError):
        store.set_secret(target, "secret")
    with pytest.raises(CredentialStubError):
        store.get_secret(target)
    with pytest.raises(CredentialStubError):
        store.delete_secret(target)


def test_in_memory_credential_store_crud_and_metadata() -> None:
    store = create_credential_store(CredentialsConfig(mode="memory"))
    assert isinstance(store, InMemoryCredentialStore)

    target = CredentialTarget(adapter="gmail", account="work")
    assert store.has_secret(target) is False

    store.set_secret(target, "super-secret-refresh-token")
    assert store.has_secret(target) is True
    assert store.get_secret(target) == "super-secret-refresh-token"

    meta = store.describe(target)
    assert meta.present is True
    assert "super-secret-refresh-token" not in repr(meta)

    store.delete_secret(target)
    assert store.has_secret(target) is False


def test_windows_vault_store_uses_winvault_keyring_without_leaking_secrets() -> None:
    fake_backend = MagicMock()
    fake_backend.__class__.__name__ = "WinVaultKeyring"
    fake_backend.__class__.__module__ = "keyring.backends.Windows"
    fake_backend.get_password.return_value = "secret-oauth-token"

    with patch("keyring.get_keyring", return_value=fake_backend):
        store = create_credential_store(CredentialsConfig(mode="windows_vault"))
        assert isinstance(store, WindowsCredentialManagerStore)
        target = CredentialTarget(adapter="gmail", account="jishnu")
        assert store.get_secret(target) == "secret-oauth-token"
        fake_backend.get_password.assert_called_with("JarvisBridge/gmail", "jishnu")

        meta = store.describe(target)
        assert meta.present is True
        assert meta.stubbed is False
        assert "secret-oauth-token" not in repr(meta)
