"""Phase 1 tests: verify the LTR queue caps concurrency and rejects on full.

These tests directly exercise ``RequestQueue`` with a stubbed dispatch path
(we monkeypatch ``forward_with_retry`` to a controllable async function) so we
can assert admission-control behavior without a live vLLM backend.

Run: ``python -m pytest tests/test_queue_concurrency.py -v``

NOTE for Windows users: ``asyncio.run`` (which pytest-asyncio uses internally)
hangs when run from Git Bash / MSYS shells due to ProactorEventLoop pipe
deadlocks. Run pytest from PowerShell, cmd.exe, or PyCharm instead.
"""
from __future__ import annotations

import asyncio

import pytest

from gateway.app import queue as queue_mod
from gateway.app.queue import QueueFullError, RequestQueue


def _patch_settings(monkeypatch, *, concurrent: int, queue_size: int):
    monkeypatch.setattr(queue_mod.settings, "LTR_MAX_CONCURRENT", concurrent, raising=False)
    monkeypatch.setattr(queue_mod.settings, "LTR_MAX_QUEUE_SIZE", queue_size, raising=False)
    monkeypatch.setattr(queue_mod.settings, "LTR_STARVATION_TIMEOUT", 9999.0, raising=False)
    monkeypatch.setattr(queue_mod.settings, "LTR_STARVATION_BOOST", 0.8, raising=False)


def _patch_forward(monkeypatch, gate: asyncio.Event, counter: list[int]):
    """Stub forward_with_retry so each call increments counter and blocks on gate."""
    async def fake_forward(request_id: str, payload: dict):
        counter[0] += 1
        await gate.wait()
        return ({"usage": {"completion_tokens": 1}}, "node-1", "test-model")

    monkeypatch.setattr(queue_mod, "forward_with_retry", fake_forward)
    monkeypatch.setattr(queue_mod, "forward_with_retry_stream", fake_forward, raising=False)


async def _run(q: RequestQueue):
    task = asyncio.create_task(q.dispatch_loop())
    return task


async def _stop(q: RequestQueue, task: asyncio.Task):
    q.stop()
    q._notify.set()
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, RuntimeError):
        pass


@pytest.mark.asyncio
async def test_concurrency_cap_not_exceeded(monkeypatch):
    """At most LTR_MAX_CONCURRENT dispatches run simultaneously."""
    _patch_settings(monkeypatch, concurrent=2, queue_size=10)
    gate = asyncio.Event()
    counter = [0]
    _patch_forward(monkeypatch, gate, counter)

    q = RequestQueue()
    task = await _run(q)
    try:
        # Enqueue 5 requests. Only 2 should start (cap=2); 3 stay queued.
        futures = [
            asyncio.ensure_future(
                q.enqueue(f"r{i}", {"messages": [{"role": "user", "content": "x"}]}, {})
            )
            for i in range(5)
        ]
        # Let the dispatch loop acquire slots and call fake_forward.
        await asyncio.sleep(0.05)

        assert counter[0] == 2, f"only 2 dispatches should start, got {counter[0]}"
        assert q._in_flight == 2, f"expected 2 in-flight, got {q._in_flight}"
        assert len(q._entries) == 3, f"expected 3 still queued, got {len(q._entries)}"

        # Open the gate — all 5 should now drain.
        gate.set()
        await asyncio.gather(*futures, return_exceptions=True)
        await asyncio.sleep(0.05)

        assert counter[0] == 5, f"all 5 should have dispatched, got {counter[0]}"
        assert q._in_flight == 0
    finally:
        await _stop(q, task)


@pytest.mark.asyncio
async def test_queue_full_raises(monkeypatch):
    """Enqueue raises QueueFullError when the queue is at capacity."""
    _patch_settings(monkeypatch, concurrent=1, queue_size=3)
    gate = asyncio.Event()
    counter = [0]
    _patch_forward(monkeypatch, gate, counter)

    q = RequestQueue()
    # Don't start the dispatch loop — we want entries to pile up.
    for i in range(3):
        q._entries.append(
            queue_mod.QueueEntry(
                request_id=f"manual-{i}",
                body={"messages": []},
                user={},
                predicted_length=float(i),
                enqueue_time=0.0,
                is_stream=False,
            )
        )

    with pytest.raises(QueueFullError):
        await q.enqueue(
            "overflow",
            {"messages": [{"role": "user", "content": "hi"}]},
            {},
        )


@pytest.mark.asyncio
async def test_semaphore_released_on_exception(monkeypatch):
    """A failing dispatch must release its slot so subsequent requests don't hang."""
    _patch_settings(monkeypatch, concurrent=1, queue_size=10)

    call_count = 0

    async def failing_forward(request_id: str, payload: dict):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("boom")

    monkeypatch.setattr(queue_mod, "forward_with_retry", failing_forward)
    monkeypatch.setattr(queue_mod, "forward_with_retry_stream", failing_forward, raising=False)

    q = RequestQueue()
    task = await _run(q)
    try:
        fut1 = asyncio.ensure_future(
            q.enqueue("r1", {"messages": [{"role": "user", "content": "a"}]}, {})
        )
        await asyncio.sleep(0.05)
        assert call_count == 1, f"first dispatch should have run, calls={call_count}"

        fut2 = asyncio.ensure_future(
            q.enqueue("r2", {"messages": [{"role": "user", "content": "b"}]}, {})
        )
        await asyncio.sleep(0.05)
        # If the slot leaked, the second dispatch would never start.
        assert call_count == 2, f"second dispatch should have run, calls={call_count}"

        for fut in (fut1, fut2):
            assert fut.done()
            with pytest.raises(RuntimeError, match="boom"):
                fut.result()
    finally:
        await _stop(q, task)
