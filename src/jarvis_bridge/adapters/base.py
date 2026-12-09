"""Base adapter interface and shared health model."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class AdapterHealth:
    """Normalized health report for a single bridge adapter."""

    name: str
    ok: bool
    transport: str
    detail: str
    configured: bool = True
    status: str = "ready"
    circuit_breaker: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BridgeAdapter(Protocol):
    """Uniform contract for each app adapter."""

    name: str

    def health_check(self) -> AdapterHealth:
        """Check adapter readiness without mutating external state."""
        ...
