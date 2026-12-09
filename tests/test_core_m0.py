"""M0 acceptance tests: schema, /health, /status, audit log, and <2s kill switch."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    CoreConfig,
    FilesConfig,
    GmailConfig,
    OutlookConfig,
    ScreenConfig,
    WhatsAppConfig,
)
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.db import CORE_TABLES, CoreDatabase
from jarvis_bridge.core.kill_switch import KillSwitch
from jarvis_bridge.credentials import InMemoryCredentialStore


def _make_cfg(tmp_path: Path, *, extra_stops: list[Path] | None = None) -> BridgeConfig:
    return BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=False),
        outlook=OutlookConfig(enabled=False),
        whatsapp=WhatsAppConfig(enabled=False),
        files=FilesConfig(enabled=False),
        screen=ScreenConfig(enabled=False),
        core=CoreConfig(
            extra_stop_files=extra_stops if extra_stops is not None else [],
            kill_poll_interval_s=0.05,
        ),
    )


def _close_app_loggers(app) -> None:
    for handler in list(app.state.logger.handlers):
        app.state.logger.removeHandler(handler)
        handler.close()


def test_schema_creates_all_eight_tables(tmp_path: Path) -> None:
    db = CoreDatabase(tmp_path / "data" / "core.db")
    db.initialize()
    assert db.ping() is True
    names = set(db.table_names())
    assert set(CORE_TABLES).issubset(names)
    counts = db.table_counts()
    assert all(counts[t] == 0 for t in CORE_TABLES)


def test_health_and_status_return_200(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, credential_store=InMemoryCredentialStore())
    try:
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            h = health.json()
            assert h["status"] == "ok"
            assert h["service"] == "jarvis-core"
            assert h["db_ok"] is True
            assert h["halted"] is False

            status = client.get("/status")
            assert status.status_code == 200
            s = status.json()
            assert s["halted"] is False
            assert set(CORE_TABLES).issubset(set(s["tables"]))
            assert s["table_counts"]["audit"] >= 1
            assert len(s["recent_audit"]) >= 1
    finally:
        _close_app_loggers(app)


def test_stop_file_halts_dummy_loop_under_2s(tmp_path: Path) -> None:
    stop_file = tmp_path / "STOP"
    external_stop = tmp_path / "JarvisCore" / "STOP"
    stopper = KillSwitch(stop_files=[stop_file, external_stop], poll_interval_s=0.05)
    stopper.start_watching()

    loop_started = threading.Event()
    loop_stopped = threading.Event()
    iterations = 0

    def dummy_loop() -> None:
        nonlocal iterations
        loop_started.set()
        while not stopper.is_halted():
            iterations += 1
            if stopper.wait_or_stop(0.25):
                break
        loop_stopped.set()

    worker = threading.Thread(target=dummy_loop, daemon=True)
    worker.start()
    try:
        assert loop_started.wait(timeout=1.0)
        external_stop.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        external_stop.write_text("halt", encoding="utf-8")
        assert loop_stopped.wait(timeout=2.0), "Dummy loop did not halt within 2 seconds"
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert stopper.is_halted() is True
    finally:
        stopper.stop_watching()
        worker.join(timeout=1.0)


def test_post_kill_halts_dummy_loop_under_2s_and_audits(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, credential_store=InMemoryCredentialStore())

    loop_started = threading.Event()
    loop_stopped = threading.Event()

    def dummy_loop() -> None:
        loop_started.set()
        while not app.state.kill_switch.is_halted():
            if app.state.kill_switch.wait_or_stop(0.5):
                break
        loop_stopped.set()

    try:
        with TestClient(app) as client:
            worker = threading.Thread(target=dummy_loop, daemon=True)
            worker.start()
            assert loop_started.wait(timeout=1.0)

            t0 = time.monotonic()
            resp = client.post("/kill")
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is True
            assert body["halted"] is True

            assert loop_stopped.wait(timeout=2.0), "POST /kill did not halt loop within 2 seconds"
            elapsed = time.monotonic() - t0
            assert elapsed < 2.0

            health = client.get("/health").json()
            assert health["halted"] is True

            reset_resp = client.post("/kill/reset")
            assert reset_resp.status_code == 200
            assert reset_resp.json()["halted"] is False

            # Now test STOP file blocks /kill/reset until removed.
            cfg.core.stop_file.write_text("stop", encoding="utf-8")
            assert client.get("/health").json()["halted"] is True
            blocked_reset = client.post("/kill/reset")
            assert blocked_reset.status_code == 409
            cfg.core.stop_file.unlink()
            assert client.post("/kill/reset").status_code == 200
    finally:
        _close_app_loggers(app)


def test_audit_logger_redacts_secrets_and_writes_jsonl(tmp_path: Path) -> None:
    db = CoreDatabase(tmp_path / "data" / "core.db")
    db.initialize()
    audit_path = tmp_path / "data" / "audit.jsonl"
    audit = AuditLogger(log_path=audit_path, db=db)

    entry = audit.record(
        actor="core",
        action="llm_probe",
        payload={
            "api_key": "super-secret-key",
            "note": "Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz",
        },
        result="ok sk-1234567890abcdef123456",
    )
    assert entry.row_id is not None
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["payload"]["api_key"] == "[REDACTED]"
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in json.dumps(parsed)
    assert "sk-1234567890abcdef123456" not in parsed["result"]


def test_core_config_rejects_external_db_path(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        BridgeConfig(
            bridge_root=tmp_path,
            core=CoreConfig(db_path=Path("C:/Windows/Temp/outside.db")),
        )
