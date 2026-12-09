"""Global kill switch supporting STOP sentinel files and POST /kill (< 2s halt)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_logger = logging.getLogger("jarvis_bridge.core.kill_switch")


@dataclass(frozen=True)
class KillStatus:
    """Snapshot of the global kill switch state."""

    halted: bool
    reason: str | None
    triggered_by: str | None
    triggered_at: str | None
    active_stop_files: tuple[str, ...]
    watched_stop_files: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "halted": self.halted,
            "reason": self.reason,
            "triggered_by": self.triggered_by,
            "triggered_at": self.triggered_at,
            "active_stop_files": list(self.active_stop_files),
            "watched_stop_files": list(self.watched_stop_files),
        }


class KillSwitch:
    """Thread-safe kill switch polling STOP files and providing instant /kill signaling."""

    def __init__(
        self,
        *,
        stop_files: Sequence[Path],
        poll_interval_s: float = 0.1,
    ) -> None:
        self.stop_files: tuple[Path, ...] = tuple(Path(p) for p in stop_files)
        self.poll_interval_s = max(0.02, min(poll_interval_s, 1.0))
        self._lock = threading.Lock()
        self._halted_event = threading.Event()
        self._stop_watcher_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._callbacks: list[Callable[[], None]] = []
        self._reason: str | None = None
        self._triggered_by: str | None = None
        self._triggered_at: str | None = None

        # Respect pre-existing STOP files immediately on startup.
        self._check_stop_files()

    def register_callback(self, callback: Callable[[], None]) -> None:
        """Register a synchronous callback invoked when the kill switch trips."""
        with self._lock:
            self._callbacks.append(callback)

    def _present_stop_files(self) -> tuple[Path, ...]:
        return tuple(p for p in self.stop_files if p.exists())

    def _check_stop_files(self) -> bool:
        present = self._present_stop_files()
        if present and not self._halted_event.is_set():
            joined = ", ".join(str(p) for p in present)
            self.trigger(reason=f"STOP file detected: {joined}", actor="stop_file")
            return True
        return self._halted_event.is_set()

    def is_halted(self) -> bool:
        """Return True immediately if halted via API or if any STOP file exists."""
        if self._halted_event.is_set():
            return True
        return self._check_stop_files()

    def trigger(self, *, reason: str = "POST /kill", actor: str = "user") -> KillStatus:
        """Trip the kill switch immediately and notify registered callbacks."""
        callbacks: list[Callable[[], None]] = []
        with self._lock:
            if not self._halted_event.is_set():
                self._reason = reason
                self._triggered_by = actor
                self._triggered_at = datetime.now(tz=UTC).isoformat()
                self._halted_event.set()
                callbacks = list(self._callbacks)
        for cb in callbacks:
            try:
                cb()
            except Exception as exc:  # noqa: BLE001 - halt must notify all dependents
                _logger.warning("Kill switch callback failed: %s", exc)
        return self.status()

    def reset(self, *, actor: str = "user") -> KillStatus:
        """Clear the in-memory halt flag if no STOP file remains on disk."""
        with self._lock:
            present = self._present_stop_files()
            if present:
                joined = ", ".join(str(p) for p in present)
                raise RuntimeError(f"Cannot reset kill switch while STOP file exists: {joined}")
            self._halted_event.clear()
            self._reason = None
            self._triggered_by = actor
            self._triggered_at = None
        return self.status()

    def status(self) -> KillStatus:
        """Return current kill switch snapshot (checking disk STOP files too)."""
        self._check_stop_files()
        with self._lock:
            present = tuple(str(p) for p in self._present_stop_files())
            return KillStatus(
                halted=self._halted_event.is_set(),
                reason=self._reason,
                triggered_by=self._triggered_by,
                triggered_at=self._triggered_at,
                active_stop_files=present,
                watched_stop_files=tuple(str(p) for p in self.stop_files),
            )

    def wait_or_stop(self, timeout_s: float) -> bool:
        """Sleep up to timeout_s, returning True immediately if halted."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            if self.is_halted():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.is_halted()
            if self._halted_event.wait(timeout=min(self.poll_interval_s, remaining)):
                return True

    def start_watching(self) -> None:
        """Start background polling thread for STOP files."""
        with self._lock:
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return
            self._stop_watcher_event.clear()
            thread = threading.Thread(
                target=self._watch_loop,
                name="jarvis-core-kill-watcher",
                daemon=True,
            )
            self._watcher_thread = thread
            thread.start()

    def stop_watching(self) -> None:
        """Stop background polling thread cleanly."""
        with self._lock:
            thread = self._watcher_thread
            self._stop_watcher_event.set()
            self._watcher_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    def _watch_loop(self) -> None:
        while not self._stop_watcher_event.is_set():
            self._check_stop_files()
            self._stop_watcher_event.wait(timeout=self.poll_interval_s)
