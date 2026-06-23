"""Per-node circuit breaker for the gateway's retry layer.

When an inference node starts failing (returning 502/503/504 or timing out),
the circuit opens so subsequent requests skip it entirely for a cooldown
period. This complements the LTR queue's semaphore (Phase 1): the semaphore
caps burst size, the breaker routes around unhealthy nodes.

Three states (classic pattern):
- CLOSED:    normal operation; failures increment a counter.
- OPEN:      requests are rejected immediately (can_try returns False)
             until ``recovery_timeout`` elapses.
- HALF_OPEN: after recovery, the next request is allowed through as a probe.
             Success → CLOSED. Failure → back to OPEN.

The registry is keyed by node_id and guarded by an asyncio.Lock. A module-
level singleton ``circuit_registry`` is imported by retry.py.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict

from shared.utils import get_logger

log = get_logger(__name__)


class BreakerState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class NodeBreaker:
    """Circuit breaker for a single inference node."""

    node_id: str
    failure_threshold: int = 3
    recovery_timeout: float = 30.0
    state: BreakerState = BreakerState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0  # monotonic timestamp when OPEN was entered

    def can_try(self) -> bool:
        """Return True if the caller may attempt this node.

        On CLOSED or HALF_OPEN, returns True. On OPEN, returns False until
        ``recovery_timeout`` has elapsed, at which point the breaker
        transitions to HALF_OPEN and returns True (probe request).
        """
        if self.state == BreakerState.OPEN:
            if time.monotonic() - self.opened_at >= self.recovery_timeout:
                self.state = BreakerState.HALF_OPEN
                log.info(f"Circuit {self.node_id}: OPEN -> HALF_OPEN (probing)")
                return True
            return False
        return True

    def record_success(self) -> None:
        if self.state != BreakerState.CLOSED:
            log.info(f"Circuit {self.node_id}: {self.state.value} -> CLOSED (success)")
        self.state = BreakerState.CLOSED
        self.consecutive_failures = 0

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.state == BreakerState.HALF_OPEN:
            # Probe failed — go back to OPEN immediately.
            self._open()
            return
        if self.consecutive_failures >= self.failure_threshold:
            self._open()

    def _open(self) -> None:
        self.state = BreakerState.OPEN
        self.opened_at = time.monotonic()
        log.warning(
            f"Circuit {self.node_id}: -> OPEN "
            f"(failures={self.consecutive_failures})"
        )

    def reset(self) -> None:
        """Force-reset to CLOSED (admin operation)."""
        self.state = BreakerState.CLOSED
        self.consecutive_failures = 0
        self.opened_at = 0.0

    def snapshot(self) -> dict:
        return {
            "node_id": self.node_id,
            "state": self.state.value,
            "consecutive_failures": self.consecutive_failures,
            "failure_threshold": self.failure_threshold,
            "recovery_timeout": self.recovery_timeout,
        }


class CircuitBreakerRegistry:
    """Process-wide registry of per-node breakers."""

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout: float = 30.0,
    ) -> None:
        self._breakers: Dict[str, NodeBreaker] = {}
        self._lock = asyncio.Lock()
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout

    async def can_try(self, node_id: str) -> bool:
        async with self._lock:
            breaker = self._breakers.get(node_id)
            if breaker is None:
                return True  # never seen — assume healthy
            return breaker.can_try()

    async def record_success(self, node_id: str) -> None:
        async with self._lock:
            breaker = self._breakers.get(node_id)
            if breaker is not None:
                breaker.record_success()

    async def record_failure(self, node_id: str) -> None:
        async with self._lock:
            breaker = self._breakers.get(node_id)
            if breaker is None:
                breaker = NodeBreaker(
                    node_id=node_id,
                    failure_threshold=self._failure_threshold,
                    recovery_timeout=self._recovery_timeout,
                )
                self._breakers[node_id] = breaker
            breaker.record_failure()

    async def reset(self, node_id: str) -> bool:
        async with self._lock:
            breaker = self._breakers.get(node_id)
            if breaker is None:
                return False
            breaker.reset()
            return True

    async def snapshot(self) -> list[dict]:
        async with self._lock:
            return [b.snapshot() for b in self._breakers.values()]


# Module-level singleton — one registry per gateway process.
circuit_registry = CircuitBreakerRegistry()
