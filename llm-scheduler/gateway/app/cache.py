"""Exact-match response cache for the gateway.

Caches non-streaming chat completion responses keyed by a canonical hash of
the request body. Only deterministic requests (temperature <= 0.01) are
cacheable — everything else bypasses because the same prompt can yield
different outputs.

Design:
- In-memory ``OrderedDict`` providing LRU semantics via ``move_to_end`` /
  ``popitem(last=False)``. Responses are large but must be returned in
  microseconds, so SQLite is the wrong fit.
- TTL-based eviction on ``get`` (lazy expiry). A periodic sweep is not
  needed because capacity-bound LRU eviction handles growth.
- asyncio.Lock guards mutation; reads of the immutable stored tuple are
  returned without holding the lock after copy.

The cache is ORTHOGONAL to the LTR scheduling layer: a cache hit skips
the priority queue entirely, which actually makes SJF more effective on
the remaining cache-miss traffic.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from typing import Any

from shared.utils import get_logger

log = get_logger(__name__)

# Module-level singleton — one cache per gateway process.
_cache: "ResponseCache | None" = None
_cache_lock = asyncio.Lock()


def _make_key(body: dict) -> str:
    """Return SHA-256 hex of the canonical request body, or "" if not cacheable.

    A request is cacheable only when:
    - stream is falsy (we only cache non-streaming responses)
    - temperature is absent or <= 0.01 (deterministic output)

    The key covers all fields that change the output: model, messages,
    max_tokens, temperature, top_p, and other sampling fields if present.
    Canonicalized via sort_keys so reordering doesn't cause misses.
    """
    if body.get("stream"):
        return ""

    temperature = body.get("temperature", 0.0)
    try:
        if float(temperature) > 0.01:
            return ""
    except (TypeError, ValueError):
        return ""

    relevant_keys = (
        "model",
        "messages",
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "frequency_penalty",
        "presence_penalty",
        "stop",
        "seed",
    )
    canonical = {k: body[k] for k in relevant_keys if k in body}
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ResponseCache:
    """asyncio-safe LRU cache with TTL for chat completion responses."""

    def __init__(self, max_entries: int = 256, ttl_seconds: float = 300.0) -> None:
        self._store: OrderedDict[str, tuple[float, tuple[dict, str, str]]] = OrderedDict()
        self._lock = asyncio.Lock()
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._hits = 0
        self._misses = 0

    async def get(self, body: dict) -> tuple[dict, str, str] | None:
        """Return cached (response_data, node_id, model) or None.

        ``None`` is also returned for non-cacheable bodies so callers can
        treat the cache uniformly without a separate cacheability check.
        """
        key = _make_key(body)
        if not key:
            return None

        async with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None

            expires_at, value = entry
            if time.monotonic() > expires_at:
                self._store.pop(key, None)
                self._misses += 1
                return None

            self._store.move_to_end(key)
            self._hits += 1
            return value

    async def put(
        self,
        body: dict,
        response: dict,
        node_id: str,
        model: str,
    ) -> None:
        """Store a successful response. No-op for non-cacheable bodies."""
        key = _make_key(body)
        if not key:
            return

        async with self._lock:
            expires_at = time.monotonic() + self._ttl_seconds
            self._store[key] = (expires_at, (response, node_id, model))
            self._store.move_to_end(key)

            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def stats(self) -> dict:
        """Return a snapshot of cache counters (lock-free; approximate)."""
        total = self._hits + self._misses
        return {
            "size": len(self._store),
            "max_entries": self._max_entries,
            "ttl_seconds": self._ttl_seconds,
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": round(self._hits / total, 4) if total else 0.0,
        }


async def get_cache() -> ResponseCache:
    """Return the process-wide cache singleton, creating it on first use."""
    global _cache
    if _cache is None:
        async with _cache_lock:
            if _cache is None:
                from .config import settings

                _cache = ResponseCache(
                    max_entries=getattr(settings, "CACHE_MAX_ENTRIES", 256),
                    ttl_seconds=getattr(settings, "CACHE_TTL_SECONDS", 300.0),
                )
                log.info(
                    f"ResponseCache initialized "
                    f"(max_entries={_cache._max_entries}, ttl={_cache._ttl_seconds}s)"
                )
    return _cache
