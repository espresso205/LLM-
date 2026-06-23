"""Phase 4 tests: verify the circuit breaker state machine.

The breaker logic is pure (no asyncio in the NodeBreaker class itself), so
these tests run synchronously without pytest-asyncio.

Run: ``python -m pytest tests/test_circuit_breaker.py -v``
"""
from __future__ import annotations

from gateway.app.circuit_breaker import NodeBreaker, BreakerState


def test_initial_state_is_closed():
    b = NodeBreaker(node_id="n1")
    assert b.state == BreakerState.CLOSED
    assert b.can_try() is True


def test_opens_after_threshold_failures():
    b = NodeBreaker(node_id="n1", failure_threshold=3)
    b.record_failure()
    b.record_failure()
    assert b.state == BreakerState.CLOSED  # not yet
    b.record_failure()
    assert b.state == BreakerState.OPEN
    assert b.can_try() is False  # blocked immediately after opening


def test_success_resets_to_closed():
    b = NodeBreaker(node_id="n1", failure_threshold=3)
    b.record_failure()
    b.record_failure()
    b.record_success()
    assert b.state == BreakerState.CLOSED
    assert b.consecutive_failures == 0


def test_open_recovers_to_half_open_after_timeout():
    """After recovery_timeout, can_try returns True and state becomes HALF_OPEN."""
    import time
    b = NodeBreaker(node_id="n1", failure_threshold=1, recovery_timeout=0.05)
    b.record_failure()
    assert b.state == BreakerState.OPEN
    assert b.can_try() is False

    time.sleep(0.06)
    assert b.can_try() is True
    assert b.state == BreakerState.HALF_OPEN


def test_half_open_success_closes():
    """A successful probe in HALF_OPEN returns the breaker to CLOSED."""
    import time
    b = NodeBreaker(node_id="n1", failure_threshold=1, recovery_timeout=0.05)
    b.record_failure()
    time.sleep(0.06)
    b.can_try()  # transitions to HALF_OPEN
    assert b.state == BreakerState.HALF_OPEN

    b.record_success()
    assert b.state == BreakerState.CLOSED


def test_half_open_failure_reopens():
    """A failed probe in HALF_OPEN goes straight back to OPEN."""
    import time
    b = NodeBreaker(node_id="n1", failure_threshold=1, recovery_timeout=0.05)
    b.record_failure()
    time.sleep(0.06)
    b.can_try()  # HALF_OPEN

    b.record_failure()
    assert b.state == BreakerState.OPEN


def test_reset_forces_closed():
    b = NodeBreaker(node_id="n1", failure_threshold=1)
    b.record_failure()
    assert b.state == BreakerState.OPEN
    b.reset()
    assert b.state == BreakerState.CLOSED
    assert b.consecutive_failures == 0


def test_snapshot_shape():
    b = NodeBreaker(node_id="n1", failure_threshold=5, recovery_timeout=60.0)
    b.record_failure()
    snap = b.snapshot()
    assert snap["node_id"] == "n1"
    assert snap["state"] == "closed"
    assert snap["consecutive_failures"] == 1
    assert snap["failure_threshold"] == 5
    assert snap["recovery_timeout"] == 60.0
