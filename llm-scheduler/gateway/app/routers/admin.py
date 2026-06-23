"""Admin-only user management and LTR queue toggle endpoints."""
from fastapi import APIRouter, Depends, HTTPException

from ..auth import require_admin, hash_password
from ..database import get_db

router = APIRouter(prefix="/api/admin")


@router.get("/users")
async def list_users(admin: dict = Depends(require_admin)):
    db = await get_db()
    rows = await db.execute_fetchall(
        "SELECT id, username, role, is_active, created_at, last_login FROM users ORDER BY created_at DESC"
    )
    return [dict(r) for r in rows]


@router.patch("/users/{user_id}")
async def update_user(user_id: str, body: dict, admin: dict = Depends(require_admin)):
    db = await get_db()
    rows = await db.execute_fetchall("SELECT id FROM users WHERE id=?", (user_id,))
    if not rows:
        raise HTTPException(status_code=404, detail="User not found")

    updates = []
    params = []

    if "role" in body and body["role"] in ("user", "admin"):
        updates.append("role=?")
        params.append(body["role"])

    if "is_active" in body:
        updates.append("is_active=?")
        params.append(1 if body["is_active"] else 0)

    if "password" in body:
        if len(body["password"]) < 6:
            raise HTTPException(status_code=400, detail="Password too short")
        updates.append("password_hash=?")
        params.append(hash_password(body["password"]))

    if not updates:
        raise HTTPException(status_code=400, detail="No valid fields to update")

    params.append(user_id)
    await db.execute(f"UPDATE users SET {', '.join(updates)} WHERE id=?", params)
    await db.commit()
    return {"updated": user_id}


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, admin: dict = Depends(require_admin)):
    db = await get_db()
    # Prevent deleting yourself
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    rows = await db.execute_fetchall("SELECT id FROM users WHERE id=?", (user_id,))
    if not rows:
        raise HTTPException(status_code=404, detail="User not found")
    await db.execute("DELETE FROM users WHERE id=?", (user_id,))
    await db.commit()
    return {"deleted": user_id}


# ── LTR Queue Management ──────────────────────────────────────────────────


@router.get("/ltr")
async def get_ltr_status(admin: dict = Depends(require_admin)):
    """Return current LTR queue status."""
    from .. import main as main_mod
    from ..config import settings
    from ..queue import request_queue

    return {
        "use_ltr_queue": settings.USE_LTR_QUEUE,
        "dispatch_loop_running": main_mod._ltr_tasks_running,
        "queue_size": request_queue.size,
    }


@router.put("/ltr")
async def toggle_ltr(body: dict, admin: dict = Depends(require_admin)):
    """Toggle the LTR priority queue on or off at runtime.

    Body: ``{"enabled": true/false, "predictor_type": "heuristic"|"passthrough"|"ml"}``

    When LTR is already running, predictor_type is hot-swapped without restarting.
    """
    enabled = body.get("enabled")
    if enabled is None or not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="'enabled' must be a boolean")

    predictor_type = body.get("predictor_type")

    if predictor_type is not None and predictor_type not in ("heuristic", "passthrough", "ml"):
        raise HTTPException(status_code=400, detail="'predictor_type' must be heuristic, passthrough, or ml")

    from .. import main as main_mod
    from ..config import settings
    from ..queue import request_queue

    settings.USE_LTR_QUEUE = enabled

    if enabled:
        if main_mod._ltr_tasks_running:
            # Already running — hot-swap predictor
            if predictor_type is not None:
                request_queue.set_predictor(predictor_type)
        else:
            await main_mod.start_ltr_tasks(predictor_type=predictor_type)
    else:
        await main_mod.stop_ltr_tasks()

    return {
        "use_ltr_queue": settings.USE_LTR_QUEUE,
        "dispatch_loop_running": main_mod._ltr_tasks_running,
    }


# ── Response Cache ────────────────────────────────────────────────────────


@router.get("/cache/stats")
async def cache_stats(admin: dict = Depends(require_admin)):
    """Return response cache counters and current size."""
    from ..cache import get_cache
    cache = await get_cache()
    stats = cache.stats()
    # Mirror into Prometheus gauge for dashboards.
    from shared.metrics import CACHE_SIZE
    CACHE_SIZE.set(stats["size"])
    return stats


# ── Circuit Breakers ──────────────────────────────────────────────────────


@router.get("/circuit-breakers")
async def list_circuit_breakers(admin: dict = Depends(require_admin)):
    """Return the state of all per-node circuit breakers."""
    from ..circuit_breaker import circuit_registry
    return {"breakers": await circuit_registry.snapshot()}


@router.post("/circuit-breakers/{node_id}/reset")
async def reset_circuit_breaker(node_id: str, admin: dict = Depends(require_admin)):
    """Force-reset a node's circuit breaker to CLOSED."""
    from ..circuit_breaker import circuit_registry
    reset = await circuit_registry.reset(node_id)
    if not reset:
        raise HTTPException(status_code=404, detail=f"No breaker for node {node_id}")
    return {"reset": node_id}
