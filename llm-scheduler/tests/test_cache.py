"""Phase 2 tests: verify the response cache key generation and LRU behavior.

Key generation is pure (no asyncio), so these tests run anywhere.
The async ``get``/``put`` behavior is exercised via the live service.

Run: ``python -m pytest tests/test_cache.py -v``
"""
from __future__ import annotations

from gateway.app.cache import ResponseCache, _make_key


def test_make_key_identical_bodies_hash_equal():
    body = {
        "model": "llama",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 100,
        "temperature": 0,
    }
    assert _make_key(body) == _make_key(dict(body))


def test_make_key_field_reorder_hash_equal():
    """Key is order-independent because we sort_keys in the canonical JSON."""
    b1 = {"model": "a", "messages": [], "temperature": 0, "max_tokens": 50}
    b2 = {"max_tokens": 50, "messages": [], "model": "a", "temperature": 0}
    assert _make_key(b1) == _make_key(b2)


def test_make_key_high_temperature_not_cacheable():
    body = {"model": "a", "messages": [], "temperature": 0.7}
    assert _make_key(body) == ""


def test_make_key_streaming_not_cacheable():
    body = {"model": "a", "messages": [], "temperature": 0, "stream": True}
    assert _make_key(body) == ""


def test_make_key_different_prompts_differ():
    b1 = {"model": "a", "messages": [{"role": "user", "content": "hi"}], "temperature": 0}
    b2 = {"model": "a", "messages": [{"role": "user", "content": "bye"}], "temperature": 0}
    assert _make_key(b1) != _make_key(b2)


def test_make_key_ignores_metadata_fields():
    """user / request_id must not affect the cache key."""
    b1 = {"model": "a", "messages": [], "temperature": 0, "user": "alice"}
    b2 = {"model": "a", "messages": [], "temperature": 0, "user": "bob"}
    assert _make_key(b1) == _make_key(b2)


def test_stats_initial_state():
    cache = ResponseCache(max_entries=10, ttl_seconds=60)
    s = cache.stats()
    assert s["size"] == 0
    assert s["hits"] == 0
    assert s["misses"] == 0
    assert s["hit_rate"] == 0.0
