"""Resilience primitives: clear error codes, exponential backoff retry, and circuit breakers."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar

T = TypeVar("T")


class BridgeErrorCode(str, Enum):
    """Normalized machine-readable error codes for JarvisBridge."""

    AUTH_MISSING = "AUTH_MISSING"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    PATH_FORBIDDEN = "PATH_FORBIDDEN"
    TRANSPORT_UNAVAILABLE = "TRANSPORT_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    UPSTREAM_TIMEOUT = "UPSTREAM_TIMEOUT"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    PHASE_CAP_BLOCKED = "PHASE_CAP_BLOCKED"
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class BridgeError(RuntimeError):
    """Structured error carrying a BridgeErrorCode and retryability flag."""

    def __init__(
        self,
        code: BridgeErrorCode,
        message: str,
        *,
        retryable: bool = False,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": self.code.value,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff with jitter for transient adapter failures."""

    max_attempts: int = 3
    base_delay_s: float = 0.2
    max_delay_s: float = 2.0
    jitter_ratio: float = 0.2

    def compute_delay(self, attempt: int) -> float:
        raw = min(self.max_delay_s, self.base_delay_s * (2 ** max(0, attempt - 1)))
        jitter = raw * self.jitter_ratio * random.uniform(-1.0, 1.0)
        return max(0.0, raw + jitter)

    def execute(
        self,
        fn: Callable[[], T],
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> T:
        attempts = max(1, self.max_attempts)
        last_exc: BridgeError | None = None
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except BridgeError as exc:
                last_exc = exc
                if not exc.retryable or attempt >= attempts:
                    raise
                sleep_fn(self.compute_delay(attempt))
            except (TimeoutError, ConnectionError) as exc:
                last_exc = BridgeError(
                    BridgeErrorCode.UPSTREAM_TIMEOUT
                    if isinstance(exc, TimeoutError)
                    else BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                    str(exc) or type(exc).__name__,
                    retryable=True,
                )
                if attempt >= attempts:
                    raise last_exc from exc
                sleep_fn(self.compute_delay(attempt))
        assert last_exc is not None
        raise last_exc


class CircuitBreaker:
    """Thread-safe circuit breaker isolating flaky external app transports."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 30.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_timeout_s = max(0.1, recovery_timeout_s)
        self._clock = clock_fn
        self._lock = threading.Lock()
        self._state = "closed"
        self._failure_count = 0
        self._opened_at: float | None = None
        self._last_error_code: str | None = None

    def _refresh_state_locked(self, now: float) -> None:
        if (
            self._state == "open"
            and self._opened_at is not None
            and (now - self._opened_at) >= self.recovery_timeout_s
        ):
            self._state = "half_open"

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_state_locked(self._clock())
            return {
                "name": self.name,
                "state": self._state,
                "failure_count": self._failure_count,
                "failure_threshold": self.failure_threshold,
                "last_error_code": self._last_error_code,
            }

    def record_success(self) -> None:
        with self._lock:
            self._state = "closed"
            self._failure_count = 0
            self._opened_at = None
            self._last_error_code = None

    def record_failure(self, error_code: BridgeErrorCode | str) -> None:
        with self._lock:
            self._failure_count += 1
            self._last_error_code = (
                error_code.value if isinstance(error_code, BridgeErrorCode) else str(error_code)
            )
            if self._failure_count >= self.failure_threshold:
                self._state = "open"
                self._opened_at = self._clock()

    def call(
        self,
        fn: Callable[[], T],
        *,
        retry_policy: RetryPolicy | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> T:
        with self._lock:
            now = self._clock()
            self._refresh_state_locked(now)
            if self._state == "open":
                raise BridgeError(
                    BridgeErrorCode.CIRCUIT_OPEN,
                    f"Circuit breaker '{self.name}' is open after repeated transport failures.",
                    retryable=True,
                    detail={"last_error_code": self._last_error_code},
                )

        runner = (
            (lambda: retry_policy.execute(fn, sleep_fn=sleep_fn))
            if retry_policy is not None
            else fn
        )
        try:
            result = runner()
        except BridgeError as exc:
            if exc.code in (
                BridgeErrorCode.TRANSPORT_UNAVAILABLE,
                BridgeErrorCode.UPSTREAM_TIMEOUT,
                BridgeErrorCode.RATE_LIMITED,
                BridgeErrorCode.INTERNAL_ERROR,
            ):
                self.record_failure(exc.code)
            raise
        else:
            self.record_success()
            return result
