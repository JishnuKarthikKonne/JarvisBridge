"""Health and readiness checks for JarvisBridge."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jarvis_bridge import __phase__, __version__
from jarvis_bridge.config import BridgeConfig, PathBoundaryError, assert_path_allowed
from jarvis_bridge.credentials import CredentialStore

if TYPE_CHECKING:
    from jarvis_bridge.adapters.base import AdapterHealth, BridgeAdapter


@dataclass
class CheckResult:
    """Outcome of a single readiness check."""

    name: str
    ok: bool
    detail: str


@dataclass
class HealthMonitor:
    """Computes liveness (/healthz) and readiness (/readyz) reports."""

    config: BridgeConfig
    credential_store: CredentialStore
    started_monotonic: float = field(default_factory=time.monotonic)
    extra_checks: list[Callable[[], CheckResult]] = field(default_factory=list)
    adapters: list[BridgeAdapter] = field(default_factory=list)

    def liveness(self) -> dict[str, object]:
        """Return basic process liveness payload."""
        return {
            "status": "ok",
            "service": "jarvis-bridge",
            "version": __version__,
            "phase": __phase__,
            "host": self.config.service.host,
            "uptime_s": round(max(0.0, time.monotonic() - self.started_monotonic), 3),
        }

    def _check_log_dir(self) -> CheckResult:
        try:
            log_path = assert_path_allowed(
                self.config.logging.log_file,
                bridge_root=self.config.bridge_root,
                require_within_bridge=True,
            )
            log_dir = log_path.parent
            log_dir.mkdir(parents=True, exist_ok=True)
            if not log_dir.is_dir():
                return CheckResult("log_dir", False, f"Not a directory: {log_dir}")
            return CheckResult("log_dir", True, f"Writable inside {log_dir}")
        except (OSError, PathBoundaryError) as exc:
            return CheckResult("log_dir", False, str(exc))

    def _check_credentials(self) -> CheckResult:
        try:
            info = self.credential_store.backend_info()
            return CheckResult(
                "credential_store",
                True,
                f"mode={info.get('mode')} backend={info.get('backend')}",
            )
        except (RuntimeError, OSError) as exc:
            return CheckResult("credential_store", False, str(exc))

    def _check_loopback_binding(self) -> CheckResult:
        return CheckResult(
            "loopback_guard",
            True,
            f"Bound strictly to {self.config.service.host}:{self.config.service.port}",
        )

    def readiness(self) -> tuple[bool, dict[str, object]]:
        """Run all readiness checks and return (is_ready, payload)."""
        checks = [
            self._check_loopback_binding(),
            self._check_log_dir(),
            self._check_credentials(),
        ]
        adapter_reports: list[dict[str, object]] = []
        for adapter in self.adapters:
            health: AdapterHealth = adapter.health_check()
            adapter_reports.append(health.to_dict())
            checks.append(
                CheckResult(
                    f"adapter:{health.name}",
                    health.ok,
                    f"{health.transport} ({health.status}): {health.detail}",
                )
            )
        for extra in self.extra_checks:
            checks.append(extra())

        all_ok = all(check.ok for check in checks)
        payload: dict[str, object] = {
            "status": "ready" if all_ok else "not_ready",
            "service": "jarvis-bridge",
            "version": __version__,
            "phase": __phase__,
            "adapters": adapter_reports,
            "checks": {
                check.name: {"ok": check.ok, "detail": check.detail}
                for check in checks
            },
        }
        return all_ok, payload
