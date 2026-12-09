"""Tests for JarvisBridge configuration schema and strict path boundary guards."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from jarvis_bridge.config import (
    BridgeConfig,
    PathBoundaryError,
    ServiceConfig,
    assert_path_allowed,
    load_config,
)


def test_default_config_is_loopback_and_contained(tmp_path: Path) -> None:
    cfg = BridgeConfig(bridge_root=tmp_path)
    assert cfg.service.host == "127.0.0.1"
    assert cfg.logging.log_file == (tmp_path / "logs" / "bridge.jsonl").resolve()
    assert cfg.path_guard.allowed_roots == [(tmp_path / "workspace").resolve()]


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "192.168.1.10", "example.com"])
def test_non_loopback_host_rejected(bad_host: str) -> None:
    with pytest.raises(ValidationError):
        ServiceConfig(host=bad_host)


@pytest.mark.parametrize(
    "forbidden_path",
    [
        r"C:\Users\jishn\Jarvis",
        r"C:\Users\jishn\Jarvis\Data\memory.db",
        r"C:\Users\jishn\AppData\Roaming\Jarvis\cache",
        r"C:\Users\jishn\AppData\Local\Jarvis",
        r"C:\Windows\System32",
        r"C:\Program Files\SomeApp",
        r"C:\ProgramData\Secret",
    ],
)
def test_protected_paths_rejected(tmp_path: Path, forbidden_path: str) -> None:
    with pytest.raises(PathBoundaryError):
        assert_path_allowed(forbidden_path, bridge_root=tmp_path, require_within_bridge=False)


def test_paths_outside_bridge_rejected_when_containment_required(tmp_path: Path) -> None:
    outside = tmp_path.parent / "somewhere_else"
    with pytest.raises(PathBoundaryError):
        assert_path_allowed(outside, bridge_root=tmp_path, require_within_bridge=True)


def test_load_toml_config_rejects_external_log_path(tmp_path: Path) -> None:
    toml_file = tmp_path / "bad_config.toml"
    toml_file.write_text(
        f'bridge_root = "{tmp_path.as_posix()}"\n[logging]\nlog_file = "C:/Windows/Temp/x.jsonl"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_config(toml_file)
