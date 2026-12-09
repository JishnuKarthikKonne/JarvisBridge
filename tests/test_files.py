"""Tests for strictly scoped Files adapter."""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis_bridge.adapters.files import FilesAdapter
from jarvis_bridge.config import BridgeConfig, PathGuardConfig
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate, ApprovalRequiredError


def test_files_adapter_blocks_jarvis_appdata_and_unapproved_paths(tmp_path: Path) -> None:
    approved_ext = tmp_path / "user_docs"
    approved_ext.mkdir()
    bridge_root = tmp_path / "bridge"
    bridge_root.mkdir()

    cfg = BridgeConfig(
        bridge_root=bridge_root,
        path_guard=PathGuardConfig(
            allowed_roots=[Path("workspace")],
            user_approved_roots=[approved_ext],
        ),
    )
    gate = ApprovalGate()
    adapter = FilesAdapter(config=cfg, approval_gate=gate)
    assert adapter.health_check().ok is True

    for forbidden in (
        r"C:\Users\jishn\Jarvis",
        r"C:\Users\jishn\AppData\Roaming\Jarvis",
        r"C:\Windows\System32\drivers\etc\hosts",
        str(tmp_path / "outside_unapproved" / "secret.txt"),
    ):
        with pytest.raises(BridgeError) as exc_info:
            adapter.read_file(forbidden)
        assert exc_info.value.code is BridgeErrorCode.PATH_FORBIDDEN


def test_files_adapter_read_write_preview_and_delete_approval(tmp_path: Path) -> None:
    approved_ext = tmp_path / "user_notes"
    approved_ext.mkdir()
    bridge_root = tmp_path / "bridge"
    bridge_root.mkdir()

    cfg = BridgeConfig(
        bridge_root=bridge_root,
        path_guard=PathGuardConfig(
            allowed_roots=[Path("workspace")],
            user_approved_roots=[approved_ext],
        ),
    )
    gate = ApprovalGate()
    adapter = FilesAdapter(config=cfg, approval_gate=gate)

    # Write inside JarvisBridge/workspace requires preview -> approval.
    preview = adapter.write_file(path="notes.txt", content="hello bridge")
    assert preview["status"] == "preview_only"
    target_file = bridge_root / "workspace" / "notes.txt"
    assert not target_file.exists()

    t = preview["ticket"]
    gate.approve(t["approval_id"], expected_hash=t["payload_hash"], approver="jishn")
    written = adapter.write_file(
        path="notes.txt",
        content="hello bridge",
        approval_id=t["approval_id"],
    )
    assert written["status"] == "file_written"
    assert adapter.read_file("notes.txt")["content"] == "hello bridge"
    assert adapter.list_dir(".")["count"] == 1
    assert adapter.search_files("*.txt")["count"] == 1

    # Also works on explicit user_approved_roots.
    ext_file = approved_ext / "ext.txt"
    ext_file.write_text("external approved", encoding="utf-8")
    assert adapter.read_file(str(ext_file))["content"] == "external approved"

    # Delete blocked without approval.
    del_blocked = adapter.delete_file(path="notes.txt")
    assert del_blocked["status"] == "blocked_pending_approval"
    assert target_file.exists()

    with pytest.raises(ApprovalRequiredError):
        adapter.delete_file(path="notes.txt", approval_id=del_blocked["ticket"]["approval_id"])

    dt = del_blocked["ticket"]
    gate.approve(dt["approval_id"], expected_hash=dt["payload_hash"], approver="jishn")
    deleted = adapter.delete_file(path="notes.txt", approval_id=dt["approval_id"])
    assert deleted["status"] == "file_deleted"
    assert not target_file.exists()
