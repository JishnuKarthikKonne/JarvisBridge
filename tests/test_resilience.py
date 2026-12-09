"""Tests for retry/backoff, circuit breaker, and error codes."""

from __future__ import annotations

import pytest

from jarvis_bridge.resilience import BridgeError, BridgeErrorCode, CircuitBreaker, RetryPolicy


def test_retry_policy_retries_transient_errors_only() -> None:
    sleeps: list[float] = []
    attempts = 0

    def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise BridgeError(
                BridgeErrorCode.UPSTREAM_TIMEOUT,
                "timed out",
                retryable=True,
            )
        return "ok"

    policy = RetryPolicy(max_attempts=3, base_delay_s=0.1, max_delay_s=1.0, jitter_ratio=0.0)
    assert policy.execute(flaky, sleep_fn=sleeps.append) == "ok"
    assert attempts == 3
    assert sleeps == [0.1, 0.2]

    # Non-retryable error fails immediately without sleep.
    non_retry_sleeps: list[float] = []
    with pytest.raises(BridgeError) as exc_info:
        policy.execute(
            lambda: (_ for _ in ()).throw(
                BridgeError(BridgeErrorCode.APPROVAL_REQUIRED, "blocked", retryable=False)
            ),
            sleep_fn=non_retry_sleeps.append,
        )
    assert exc_info.value.code is BridgeErrorCode.APPROVAL_REQUIRED
    assert non_retry_sleeps == []


def test_circuit_breaker_opens_and_recovers() -> None:
    now = 100.0
    cb = CircuitBreaker("outlook", failure_threshold=2, recovery_timeout_s=10.0, clock_fn=lambda: now)

    for _ in range(2):
        with pytest.raises(BridgeError):
            cb.call(
                lambda: (_ for _ in ()).throw(
                    BridgeError(BridgeErrorCode.TRANSPORT_UNAVAILABLE, "down", retryable=False)
                )
            )

    assert cb.status()["state"] == "open"
    with pytest.raises(BridgeError) as open_exc:
        cb.call(lambda: "never_called")
    assert open_exc.value.code is BridgeErrorCode.CIRCUIT_OPEN

    # Advance past recovery timeout -> half_open -> success closes circuit.
    now = 115.0
    assert cb.call(lambda: "recovered") == "recovered"
    assert cb.status()["state"] == "closed"
