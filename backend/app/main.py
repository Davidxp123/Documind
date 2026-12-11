import asyncio
import datetime
import logging
import os
import random
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.v1.api import api_router
from app.core.config import settings
from app.core.http_client import close_http_client, get_http_client, init_http_client
from app.core.logging_config import configure_logging, request_id_ctx
from app.core.metrics import metrics
from app.core.supabase_client import init_supabase_admin
from app.services.pinecone_store import pinecone_store
from app.services.supabase_db import SupabaseDBService
from app.worker import DocumentWorker

configure_logging()
logger = logging.getLogger("docmind.main")

PUBLIC_DIR = Path(__file__).resolve().parents[1] / "public"


async def keepalive_worker(base_url: str, interval_seconds: int) -> None:
    ping_url = f"{base_url.rstrip('/')}/health"
    logger.info("Keep-alive task started target=%s interval=%ds", ping_url, interval_seconds)
    client = get_http_client()
    while True:
        try:
            jitter = random.uniform(-15.0, 15.0)
            sleep_for = max(30.0, interval_seconds + jitter)
            await asyncio.sleep(sleep_for)
            resp = await client.get(
                ping_url,
                headers={"User-Agent": "DocuMind-KeepAlive/1.0"},
                timeout=10.0,
            )
            if 200 <= resp.status_code < 400:
                metrics.keepalive_success += 1
                metrics.last_heartbeat_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
                logger.info(
                    "Keep-alive ping ok status=%s success=%d",
                    resp.status_code,
                    metrics.keepalive_success,
                )
            else:
                metrics.keepalive_failure += 1
                logger.warning(
                    "Keep-alive ping non-2xx status=%s failures=%d",
                    resp.status_code,
                    metrics.keepalive_failure,
                )
        except asyncio.CancelledError:
            logger.info("Keep-alive task cancelled")
            break
        except Exception as exc:
            metrics.keepalive_failure += 1
            logger.warning(
                "Keep-alive ping failed err=%s failures=%d",
                exc,
                metrics.keepalive_failure,
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    t_start = time.monotonic()

    # 1. Scratch/temp directories
    os.makedirs(settings.TEMP_DIR, exist_ok=True)
    os.makedirs(settings.FASTEMBED_CACHE_DIR, exist_ok=True)

    # 2. Shared HTTP client & Supabase admin client
    await init_http_client()
    init_supabase_admin()

    # 3. Warm-load embedding model & Pinecone index handle
    try:
        await asyncio.to_thread(pinecone_store.init)
    except Exception as exc:
        logger.error("Embedding/Pinecone startup warning: %s", exc)

    # 4. Schema self-check
    schema_ok, missing_tables = await SupabaseDBService.check_schema_health()
    metrics.schema_check_passed = schema_ok
    metrics.schema_missing_tables = missing_tables

    logger.info(
        "Active stores: Postgres=Supabase(%s) Vectors=Pinecone(%s) Storage=SupabaseBucket(%s)",
        "OK" if schema_ok else f"MISSING:{','.join(missing_tables)}",
        settings.PINECONE_INDEX_NAME if settings.PINECONE_API_KEY else "DISABLED",
        settings.SUPABASE_STORAGE_BUCKET,
    )

    # 5. Embedded document worker
    worker: DocumentWorker | None = None
    worker_task: asyncio.Task | None = None
    if settings.RUN_EMBEDDED_WORKER:
        worker = DocumentWorker()
        worker_task = asyncio.create_task(worker.run())
    else:
        logger.info("Embedded worker disabled (RUN_EMBEDDED_WORKER=false)")

    # 6. Keep-alive task (off locally unless KEEP_ALIVE_ENABLED=true and URL available)
    keepalive_task: asyncio.Task | None = None
    keep_alive_url = settings.effective_keep_alive_url
    if settings.KEEP_ALIVE_ENABLED and keep_alive_url:
        keepalive_task = asyncio.create_task(
            keepalive_worker(keep_alive_url, settings.KEEP_ALIVE_INTERVAL_SECONDS)
        )
    else:
        logger.info("Keep-alive task disabled (enabled=%s url_set=%s)", settings.KEEP_ALIVE_ENABLED, bool(keep_alive_url))

    metrics.startup_duration_seconds = round(time.monotonic() - t_start, 2)
    logger.info("Startup complete duration=%.2fs rss_mb=%.2f", metrics.startup_duration_seconds, metrics.get_rss_mb())

    try:
        yield
    finally:
        if keepalive_task:
            keepalive_task.cancel()
            try:
                await keepalive_task
            except asyncio.CancelledError:
                pass

        if worker and worker_task:
            worker.request_stop()
            try:
                await asyncio.wait_for(worker_task, timeout=20.0)
            except asyncio.TimeoutError:
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass

        await close_http_client()
        logger.info("Shutdown complete")


app = FastAPI(title=settings.PROJECT_NAME, lifespan=lifespan)

# Restricted CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-Admin-Token"],
)


class ConditionalGZipMiddleware:
    """Apply GZip compression except on SSE streaming endpoints."""

    def __init__(self, app_asgi, minimum_size: int = 1000) -> None:
        self.app = app_asgi
        self.gzip = GZipMiddleware(app_asgi, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").endswith("/query/stream"):
            await self.app(scope, receive, send)
            return
        await self.gzip(scope, receive, send)


app.add_middleware(ConditionalGZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def request_context_and_limits_middleware(request: Request, call_next):
    req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    token = request_id_ctx.set(req_id)
    start = time.monotonic()

    # Enforce body size limit on non-upload routes
    path = request.url.path
    if not path.endswith("/documents/upload"):
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > settings.MAX_REQUEST_BODY_BYTES:
                    request_id_ctx.reset(token)
                    return JSONResponse(
                        status_code=413,
                        content={"detail": "Request body too large."},
                        headers={"X-Request-ID": req_id},
                    )
            except ValueError:
                pass

    try:
        response = await call_next(request)
    finally:
        duration_ms = round((time.monotonic() - start) * 1000, 1)
        request_id_ctx.reset(token)

    response.headers["X-Request-ID"] = req_id
    if path == "/health":
        logger.debug("method=%s path=%s status=%s duration_ms=%.1f", request.method, path, response.status_code, duration_ms)
    else:
        logger.info("method=%s path=%s status=%s duration_ms=%.1f", request.method, path, response.status_code, duration_ms)
    return response


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


# 1. Instant DB-free health check (GET & HEAD)
@app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
async def health():
    return {"status": "ok"}


# 2. Readiness probe
@app.get("/ready", include_in_schema=False)
async def ready():
    missing: List[str] = []
    if not settings.SUPABASE_URL:
        missing.append("env:SUPABASE_URL")
    if not settings.SUPABASE_SERVICE_ROLE_KEY:
        missing.append("env:SUPABASE_SERVICE_ROLE_KEY")
    if not settings.PINECONE_API_KEY:
        missing.append("env:PINECONE_API_KEY")
    if not settings.GROQ_API_KEY and not settings.GEMINI_API_KEY:
        missing.append("env:GROQ_API_KEY_or_GEMINI_API_KEY")
    if not metrics.embedding_model_loaded:
        missing.append("embedding_model")
    if not metrics.schema_check_passed:
        missing.extend([f"table:{t}" for t in metrics.schema_missing_tables] or ["schema_check"])

    if missing:
        return JSONResponse(status_code=503, content={"ready": False, "missing": missing})
    return {"ready": True, "uptime_seconds": metrics.uptime_seconds}


# 3. API Routers (/api/v1 and /api alias)
app.include_router(api_router, prefix=settings.API_V1_STR)
app.include_router(api_router, prefix="/api", include_in_schema=False)


# 4. Static Next.js assets with cache headers
class ImmutableStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200 and path.startswith("static/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


if PUBLIC_DIR.is_dir():
    next_static_dir = PUBLIC_DIR / "_next"
    if next_static_dir.is_dir():
        app.mount("/_next", ImmutableStaticFiles(directory=str(next_static_dir)), name="next_static")
else:
    logger.warning("Frontend public directory not found at %s. API running without static frontend.", PUBLIC_DIR)


def _html_file_response(file_path: Path, status_code: int = 200) -> FileResponse:
    return FileResponse(
        str(file_path),
        status_code=status_code,
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/", include_in_schema=False)
async def serve_root():
    if not PUBLIC_DIR.is_dir():
        raise HTTPException(status_code=404, detail="Frontend public directory not found")
    index_file = PUBLIC_DIR / "index.html"
    if index_file.is_file():
        return _html_file_response(index_file)
    raise HTTPException(status_code=404, detail="Index file not found")


@app.get("/{full_path:path}", include_in_schema=False)
async def serve_frontend(full_path: str):
    if full_path == "api" or full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="API endpoint not found")

    if not PUBLIC_DIR.is_dir():
        raise HTTPException(status_code=404, detail="Frontend public directory not found")

    clean_path = full_path.strip("/")
    if not clean_path:
        index_file = PUBLIC_DIR / "index.html"
        if index_file.is_file():
            return _html_file_response(index_file)
        raise HTTPException(status_code=404, detail="Index file not found")

    try:
        resolved_public = PUBLIC_DIR.resolve()
        resolved_target = (PUBLIC_DIR / clean_path).resolve()
        if not resolved_target.is_relative_to(resolved_public):
            raise HTTPException(status_code=403, detail="Forbidden")
    except (ValueError, RuntimeError):
        raise HTTPException(status_code=403, detail="Forbidden")

    if resolved_target.is_file():
        if resolved_target.suffix == ".html":
            return _html_file_response(resolved_target)
        return FileResponse(str(resolved_target))

    index_candidate = resolved_target / "index.html"
    if index_candidate.is_file():
        return _html_file_response(index_candidate)

    html_candidate = resolved_target.with_suffix(".html")
    if html_candidate.is_file():
        return _html_file_response(html_candidate)

    parts = clean_path.split("/")
    if parts[0] == "workspace":
        placeholder = PUBLIC_DIR / "workspace" / "default" / "index.html"
        if not placeholder.is_file():
            placeholder = PUBLIC_DIR / "workspace" / "index.html"
        if placeholder.is_file():
            return _html_file_response(placeholder)

    not_found_file = PUBLIC_DIR / "404.html"
    if not not_found_file.is_file():
        not_found_file = PUBLIC_DIR / "404" / "index.html"
    if not_found_file.is_file():
        return _html_file_response(not_found_file, status_code=404)

    fallback_index = PUBLIC_DIR / "index.html"
    if fallback_index.is_file():
        return _html_file_response(fallback_index, status_code=404)

    raise HTTPException(status_code=404, detail="Not found")
