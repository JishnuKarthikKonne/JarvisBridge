"""Strictly scoped Files adapter (JarvisBridge workspace + user-approved folders only)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from jarvis_bridge.adapters.base import AdapterHealth
from jarvis_bridge.config import (
    BridgeConfig,
    PathBoundaryError,
    assert_path_allowed,
)
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate, RiskTier


def _is_within(candidate: Path, parent: Path) -> bool:
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


class FilesAdapter:
    """File operations confined strictly to JarvisBridge + user-approved folders."""

    name = "files"

    def __init__(
        self,
        *,
        config: BridgeConfig,
        approval_gate: ApprovalGate,
    ) -> None:
        self.config = config
        self.files_config = config.files
        self.approval_gate = approval_gate
        self.allowed_roots: tuple[Path, ...] = tuple(
            list(config.path_guard.allowed_roots) + list(config.path_guard.user_approved_roots)
        )
        self.default_root: Path = (
            self.allowed_roots[0]
            if self.allowed_roots
            else (config.bridge_root / "workspace").resolve(strict=False)
        )

    def _resolve_scoped_path(self, raw_path: str | Path) -> Path:
        raw_str = str(raw_path).strip()
        if not raw_str:
            raise BridgeError(BridgeErrorCode.INVALID_INPUT, "Path cannot be empty.")

        candidate = Path(os.path.expandvars(raw_str)).expanduser()
        if not candidate.is_absolute():
            candidate = self.default_root / candidate

        try:
            # Check both unresolved (against protected names) and resolved (symlink escape).
            checked = assert_path_allowed(
                candidate,
                bridge_root=self.config.bridge_root,
                require_within_bridge=False,
            )
            resolved = checked.resolve(strict=False)
            assert_path_allowed(
                resolved,
                bridge_root=self.config.bridge_root,
                require_within_bridge=False,
            )
        except PathBoundaryError as exc:
            raise BridgeError(
                BridgeErrorCode.PATH_FORBIDDEN,
                str(exc),
                retryable=False,
            ) from exc

        if not any(_is_within(resolved, root) for root in self.allowed_roots):
            raise BridgeError(
                BridgeErrorCode.PATH_FORBIDDEN,
                f"Path '{resolved}' is outside allowed JarvisBridge/user-approved roots.",
                retryable=False,
                detail={"allowed_roots": [str(r) for r in self.allowed_roots]},
            )
        return resolved

    def health_check(self) -> AdapterHealth:
        if not self.files_config.enabled:
            return AdapterHealth(
                name=self.name,
                ok=False,
                configured=False,
                status="disabled",
                transport="local_scoped",
                detail="Files adapter disabled in config.",
            )
        try:
            self.default_root.mkdir(parents=True, exist_ok=True)
            for root in self.allowed_roots:
                assert_path_allowed(root, bridge_root=self.config.bridge_root, require_within_bridge=False)
            return AdapterHealth(
                name=self.name,
                ok=True,
                configured=True,
                status="ready",
                transport="local_scoped",
                detail=f"{len(self.allowed_roots)} scoped root(s) active; Jarvis/system paths blocked.",
            )
        except (OSError, PathBoundaryError) as exc:
            return AdapterHealth(
                name=self.name,
                ok=False,
                configured=False,
                status="unavailable",
                transport="local_scoped",
                detail=str(exc),
            )

    def list_dir(self, path: str = ".") -> dict[str, Any]:
        target = self._resolve_scoped_path(path)
        self.approval_gate.evaluate(
            adapter=self.name,
            action="list_dir",
            risk_tier=RiskTier.READ,
            params={"path": str(target)},
            summary=f"List directory '{target}'",
        )
        if not target.exists():
            raise BridgeError(BridgeErrorCode.NOT_FOUND, f"Directory not found: '{target}'.")
        if not target.is_dir():
            raise BridgeError(BridgeErrorCode.INVALID_INPUT, f"Not a directory: '{target}'.")

        entries = []
        for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            entries.append(
                {
                    "name": entry.name,
                    "path": str(entry),
                    "is_dir": entry.is_dir(),
                    "size_bytes": entry.stat().st_size if entry.is_file() else None,
                }
            )
        return {
            "status": "allowed",
            "risk_tier": RiskTier.READ.value,
            "path": str(target),
            "count": len(entries),
            "entries": entries,
        }

    def search_files(self, pattern: str = "*", *, root: str = ".") -> dict[str, Any]:
        cleaned = pattern.strip() or "*"
        base = self._resolve_scoped_path(root)
        self.approval_gate.evaluate(
            adapter=self.name,
            action="search_files",
            risk_tier=RiskTier.READ,
            params={"root": str(base), "pattern": cleaned},
            summary=f"Search '{cleaned}' under '{base}'",
        )
        if not base.is_dir():
            raise BridgeError(BridgeErrorCode.NOT_FOUND, f"Search root not found: '{base}'.")

        matches: list[str] = []
        for candidate in base.rglob(cleaned):
            try:
                safe = self._resolve_scoped_path(candidate)
            except BridgeError:
                continue
            matches.append(str(safe))
            if len(matches) >= self.files_config.max_search_results:
                break

        return {
            "status": "allowed",
            "risk_tier": RiskTier.READ.value,
            "root": str(base),
            "pattern": cleaned,
            "count": len(matches),
            "matches": matches,
        }

    def read_file(self, path: str) -> dict[str, Any]:
        target = self._resolve_scoped_path(path)
        self.approval_gate.evaluate(
            adapter=self.name,
            action="read_file",
            risk_tier=RiskTier.READ,
            params={"path": str(target)},
            summary=f"Read file '{target}'",
        )
        if not target.is_file():
            raise BridgeError(BridgeErrorCode.NOT_FOUND, f"File not found: '{target}'.")

        size = target.stat().st_size
        if size > self.files_config.max_read_bytes:
            raise BridgeError(
                BridgeErrorCode.INVALID_INPUT,
                f"File '{target.name}' ({size} bytes) exceeds max_read_bytes ({self.files_config.max_read_bytes}).",
            )
        content = target.read_text(encoding="utf-8", errors="replace")
        return {
            "status": "allowed",
            "risk_tier": RiskTier.READ.value,
            "path": str(target),
            "size_bytes": size,
            "content": content,
        }

    def write_file(
        self,
        *,
        path: str,
        content: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        target = self._resolve_scoped_path(path)
        params = {"path": str(target), "content": content}

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="write_file",
                risk_tier=RiskTier.MUTATE_LOW,
                params=params,
                summary=f"Write {len(content)} chars to '{target}'",
                preview={
                    "path": str(target),
                    "content_preview": content[:200],
                    "content_length": len(content),
                    "exists": target.exists(),
                },
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="write_file",
            params=params,
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {
            "status": "file_written",
            "risk_tier": RiskTier.MUTATE_LOW.value,
            "approval_id": approval_id,
            "path": str(target),
            "size_bytes": target.stat().st_size,
        }

    def delete_file(
        self,
        *,
        path: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        target = self._resolve_scoped_path(path)
        params = {"path": str(target)}

        if approval_id is None:
            decision = self.approval_gate.evaluate(
                adapter=self.name,
                action="delete_file",
                risk_tier=RiskTier.HIGH_RISK,
                params=params,
                summary=f"DELETE file '{target}'",
                preview={"path": str(target), "exists": target.exists()},
            )
            return decision.to_dict()

        self.approval_gate.consume_approved(
            approval_id,
            adapter=self.name,
            action="delete_file",
            params=params,
        )
        if not target.is_file():
            raise BridgeError(BridgeErrorCode.NOT_FOUND, f"File not found: '{target}'.")
        target.unlink()
        return {
            "status": "file_deleted",
            "risk_tier": RiskTier.HIGH_RISK.value,
            "approval_id": approval_id,
            "path": str(target),
        }
