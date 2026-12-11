from typing import Optional
from fastapi import APIRouter, Header, HTTPException

from app.core.config import settings
from app.core.metrics import metrics
from app.services.supabase_db import SupabaseDBService

router = APIRouter()


def _verify_admin_token(authorization: Optional[str], x_admin_token: Optional[str]) -> None:
    if not settings.ADMIN_TOKEN:
        raise HTTPException(status_code=503, detail="ADMIN_TOKEN is not configured")

    token = x_admin_token or ""
    if not token and authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1]

    if token != settings.ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid admin token")


@router.get("/metrics")
async def get_admin_metrics(
    authorization: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
):
    _verify_admin_token(authorization, x_admin_token)
    try:
        queue_depth = await SupabaseDBService.get_queue_depth()
    except Exception:
        queue_depth = {"queued": -1, "processing": -1}

    return {
        "uptime_seconds": metrics.uptime_seconds,
        "startup_duration_seconds": metrics.startup_duration_seconds,
        "rss_mb": metrics.get_rss_mb(),
        "queue_depth": queue_depth,
        "worker": {
            "embedded_enabled": settings.RUN_EMBEDDED_WORKER,
            "running": metrics.worker_running,
            "concurrency_limit": settings.DOC_WORKER_CONCURRENCY,
            "active_jobs": metrics.worker_active_jobs,
        },
        "llm": {
            "concurrency_limit": settings.MAX_CONCURRENT_LLM_CALLS,
            "in_flight": metrics.in_flight_llm_calls,
        },
        "keep_alive": {
            "enabled": settings.KEEP_ALIVE_ENABLED,
            "success_count": metrics.keepalive_success,
            "failure_count": metrics.keepalive_failure,
            "last_heartbeat_at": metrics.last_heartbeat_at,
        },
        "readiness": {
            "embedding_model_loaded": metrics.embedding_model_loaded,
            "schema_check_passed": metrics.schema_check_passed,
            "schema_missing_tables": metrics.schema_missing_tables,
        },
    }
