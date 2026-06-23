"""httpx retry logic with node exclusion and circuit breaking for the gateway.

Phase 4 improvements over the original:
- Shared ``httpx.AsyncClient`` with a connection pool, replacing the per-call
  ``async with httpx.AsyncClient(...)`` pattern that did DNS+TCP+TLS on every
  request. Connection setup drops from ~50ms to <5ms under keep-alive reuse.
- Per-node circuit breaker: after ``failure_threshold`` consecutive failures,
  a node is skipped for ``recovery_timeout`` seconds. This prevents retry
  storms from piling onto a dead node.
- 4xx passthrough: client errors (400/401/403/404/422/429) are returned
  immediately without consuming a retry slot — they are not node failures.
"""
import asyncio
import httpx
from shared.utils import get_logger
from .config import settings
from .circuit_breaker import circuit_registry

log = get_logger(__name__)

MAX_RETRIES = 3
RETRY_STATUS = {502, 503, 504}
# Client errors that should pass through without retry.
PASSTHROUGH_STATUS = {400, 401, 403, 404, 422, 429}

# ── Shared connection-pooled client ────────────────────────────────────────
# A single AsyncClient is reused across all requests so TCP/TLS connections
# are kept alive. Created lazily on first use because httpx.AsyncClient must
# be instantiated inside an async context on some platforms.

_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()


def _get_client() -> httpx.AsyncClient:
    """Return the shared client, creating it on first call.

    Synchronous because the client constructor itself is sync; only its I/O
    methods are async. The pool limits bound concurrent connections so we
    don't exhaust file descriptors under load.
    """
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(180.0, connect=10.0, read=170.0),
            limits=httpx.Limits(
                max_connections=50,
                max_keepalive_connections=20,
                keepalive_expiry=30.0,
            ),
        )
    return _client


async def close_client() -> None:
    """Close the shared client. Call on application shutdown."""
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


async def _pick_node(request_id: str, exclude: list[str]) -> dict:
    """Ask the scheduler for a node, excluding any in the exclude list."""
    client = _get_client()
    r = await client.post(
        f"{settings.SCHEDULER_URL}/api/schedule",
        json={"request_id": request_id, "exclude_nodes": exclude},
        headers={"X-Internal-Token": settings.INTERNAL_TOKEN},
        timeout=5.0,
    )
    r.raise_for_status()
    return r.json()


async def forward_with_retry(request_id: str, payload: dict) -> tuple[dict, str, str]:
    """Forward a non-streaming request with circuit-broken retry.

    Returns (response_json, node_id, actual_model).
    Raises the last exception if all retries fail (or all nodes are open).
    """
    tried: list[str] = []
    last_exc: Exception | None = None
    resolved_model = ""
    client = _get_client()

    for attempt in range(MAX_RETRIES):
        try:
            sched = await _pick_node(request_id, tried)
        except Exception as exc:
            raise RuntimeError(f"Scheduler unavailable: {exc}") from exc

        node_id = sched["node_id"]
        node_url = sched["node_url"]

        # Circuit breaker: skip nodes that are OPEN.
        if not await circuit_registry.can_try(node_id):
            log.info(f"Request {request_id}: skipping {node_id} (circuit OPEN)")
            tried.append(node_id)
            if len(tried) >= MAX_RETRIES:
                raise RuntimeError(
                    f"All nodes circuit-open or excluded: {tried}"
                )
            continue

        tried.append(node_id)

        # Resolve "auto" model name from the actual node.
        actual_payload = payload
        if payload.get("model") in ("auto", "", None):
            try:
                mr = await client.get(
                    f"{node_url}/api/model",
                    headers={"X-Internal-Token": settings.INTERNAL_TOKEN},
                    timeout=5.0,
                )
                if mr.status_code == 200:
                    models = mr.json().get("data", [])
                    if models:
                        resolved_model = models[0]["id"]
                        actual_payload = {**payload, "model": resolved_model}
            except Exception:
                pass  # keep original payload if lookup fails
        else:
            resolved_model = payload.get("model", "")

        try:
            r = await client.post(
                f"{node_url}/v1/chat/completions",
                json=actual_payload,
            )

            if r.status_code in PASSTHROUGH_STATUS:
                # Client error — don't retry, don't blame the node.
                return r.json(), node_id, resolved_model

            if r.status_code in RETRY_STATUS:
                await circuit_registry.record_failure(node_id)
                raise httpx.HTTPStatusError(
                    f"Retryable {r.status_code}", request=r.request, response=r
                )

            r.raise_for_status()
            await circuit_registry.record_success(node_id)
            return r.json(), node_id, resolved_model

        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            last_exc = exc
            await circuit_registry.record_failure(node_id)
            wait = 0.1 * (2 ** attempt)
            log.warning(
                f"Request {request_id} attempt {attempt + 1} via {node_id} failed: {exc}. "
                f"Retrying in {wait:.2f}s"
            )
            await asyncio.sleep(wait)

    raise last_exc  # type: ignore[misc]


async def forward_with_retry_stream(request_id: str, payload: dict):
    """Streaming variant of forward_with_retry.

    Yields raw SSE bytes from the selected node.
    Retries only during node selection / connection phase;
    once streaming starts, no further retries are attempted.
    Returns a tuple: (async_generator, node_id, resolved_model)
    """
    tried: list[str] = []
    last_exc: Exception | None = None
    resolved_model = ""
    client = _get_client()

    for attempt in range(MAX_RETRIES):
        try:
            sched = await _pick_node(request_id, tried)
        except Exception as exc:
            raise RuntimeError(f"Scheduler unavailable: {exc}") from exc

        node_id = sched["node_id"]
        node_url = sched["node_url"]

        if not await circuit_registry.can_try(node_id):
            log.info(f"Stream {request_id}: skipping {node_id} (circuit OPEN)")
            tried.append(node_id)
            continue

        tried.append(node_id)

        actual_payload = payload
        if payload.get("model") in ("auto", "", None):
            try:
                mr = await client.get(
                    f"{node_url}/api/model",
                    headers={"X-Internal-Token": settings.INTERNAL_TOKEN},
                    timeout=5.0,
                )
                if mr.status_code == 200:
                    models = mr.json().get("data", [])
                    if models:
                        resolved_model = models[0]["id"]
                        actual_payload = {**payload, "model": resolved_model}
            except Exception:
                pass
        else:
            resolved_model = payload.get("model", "")

        try:
            # Open the streaming connection. We do NOT close the shared client
            # on cleanup — only the stream context manager.
            req = client.stream(
                "POST",
                f"{node_url}/v1/chat/completions",
                json=actual_payload,
            )
            response = await req.__aenter__()

            if response.status_code in RETRY_STATUS:
                await req.__aexit__(None, None, None)
                await circuit_registry.record_failure(node_id)
                raise httpx.HTTPStatusError(
                    f"Retryable {response.status_code}",
                    request=response.request,
                    response=response,
                )

            if response.status_code in PASSTHROUGH_STATUS:
                # Client error during streaming — let the body flow; the
                # caller will see the error JSON. Don't blame the node.
                pass
            else:
                response.raise_for_status()

            await circuit_registry.record_success(node_id)

            async def _stream_and_cleanup():
                try:
                    async for chunk in response.aiter_bytes():
                        yield chunk
                finally:
                    await req.__aexit__(None, None, None)

            return _stream_and_cleanup(), node_id, resolved_model

        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            last_exc = exc
            await circuit_registry.record_failure(node_id)
            wait = 0.1 * (2 ** attempt)
            log.warning(
                f"Stream request {request_id} attempt {attempt + 1} via {node_id} failed: {exc}. "
                f"Retrying in {wait:.2f}s"
            )
            await asyncio.sleep(wait)

    raise last_exc  # type: ignore[misc]
