"""Tests for /healthz and /readyz HTTP endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    FilesConfig,
    GmailConfig,
    OutlookConfig,
    ScreenConfig,
    WhatsAppConfig,
)
from jarvis_bridge.credentials import InMemoryCredentialStore
from jarvis_bridge.health import CheckResult, HealthMonitor


def _disabled_adapters_cfg(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=False),
        outlook=OutlookConfig(enabled=False),
        whatsapp=WhatsAppConfig(enabled=False),
        files=FilesConfig(enabled=False),
        screen=ScreenConfig(enabled=False),
    )


def test_healthz_and_readyz_return_200(tmp_path: Path) -> None:
    cfg = _disabled_adapters_cfg(tmp_path)
    app = create_app(cfg, credential_store=InMemoryCredentialStore())

    try:
        with TestClient(app) as client:
            health = client.get("/healthz")
            assert health.status_code == 200
            health_body = health.json()
            assert health_body["status"] == "ok"
            assert health_body["phase"] == 2
            assert health_body["host"] == "127.0.0.1"

            ready = client.get("/readyz")
            assert ready.status_code == 200
            ready_body = ready.json()
            assert ready_body["status"] == "ready"
            assert ready_body["adapters"] == []
            assert ready_body["checks"]["loopback_guard"]["ok"] is True
            assert ready_body["checks"]["log_dir"]["ok"] is True
            assert ready_body["checks"]["credential_store"]["ok"] is True
    finally:
        for handler in list(app.state.logger.handlers):
            app.state.logger.removeHandler(handler)
            handler.close()


def test_readyz_returns_503_when_check_fails(tmp_path: Path) -> None:
    cfg = _disabled_adapters_cfg(tmp_path)
    store = InMemoryCredentialStore()
    monitor = HealthMonitor(
        config=cfg,
        credential_store=store,
        extra_checks=[lambda: CheckResult("simulated_dep", False, "offline")],
    )
    app = create_app(cfg, credential_store=store, health_monitor=monitor)

    try:
        with TestClient(app) as client:
            ready = client.get("/readyz")
            assert ready.status_code == 503
            body = ready.json()
            assert body["status"] == "not_ready"
            assert body["checks"]["simulated_dep"]["ok"] is False
    finally:
        for handler in list(app.state.logger.handlers):
            app.state.logger.removeHandler(handler)
            handler.close()
