from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.auth import require_scope
from app.core.redis_client import redis_client
from app.api.sync_routes import router as sync_router
from app.api.resume_routes import router as resume_router
from app.api.job_routes import router as job_router
from app.api.job_read_routes import router as job_read_router
from app.api.candidate_routes import router as candidate_router
from app.api.score_routes import router as score_router
from app.api.embedding_routes import router as embedding_router
from app.api.api_key_admin_routes import router as api_key_admin_router
from app.api.workflow_run_routes import router as workflow_run_router
from app.config import settings
from app.config.logging import logger
from app.database.mysql import mysql_engine
from app.database.postgres import postgres_engine
from app.observability.metrics import metrics_payload, set_process_role
from app.workers.scheduler import start_scheduler, shutdown_scheduler
from app.workers.workflow_queue_worker import (
    start_workflow_worker,
    stop_workflow_worker,
)
from app.api.score_admin_routes import router as score_admin_router

@asynccontextmanager
async def lifespan(_app: FastAPI):
    set_process_role("api")
    logger.info(f"{settings.APP_NAME} started in {settings.APP_ENV} mode")
    if settings.WORKFLOW_WORKER_ENABLED:
        start_workflow_worker()
    else:
        logger.info("[workflow-queue] in-process worker disabled")
    if settings.WORKFLOW_SCHEDULER_ENABLED:
        start_scheduler()
    else:
        logger.info(
            "[scheduler] disabled; set WORKFLOW_SCHEDULER_ENABLED=true to enable"
        )
    try:
        yield
    finally:
        if settings.WORKFLOW_SCHEDULER_ENABLED:
            await shutdown_scheduler()
        if settings.WORKFLOW_WORKER_ENABLED:
            await stop_workflow_worker()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    lifespan=lifespan,
)

# Key management is only for key_admin.
protected_admin = [Depends(require_scope("key_admin"))]

# Frontend/read-only APIs: read or read_write.
protected_read = [Depends(require_scope("read", "read_write"))]

# Backend/system APIs: read_write only.
protected_backend = [Depends(require_scope("read_write"))]
protected_scoring_admin = [Depends(require_scope("read_write", "key_admin"))]

app.include_router(api_key_admin_router, dependencies=protected_admin)

app.include_router(candidate_router, dependencies=protected_read)
app.include_router(job_read_router, dependencies=protected_read)
app.include_router(score_router, dependencies=protected_read)

app.include_router(sync_router, dependencies=protected_backend)
app.include_router(resume_router, dependencies=protected_backend)
app.include_router(job_router, dependencies=protected_backend)
app.include_router(embedding_router, dependencies=protected_backend)
app.include_router(score_admin_router, dependencies=protected_scoring_admin)
app.include_router(workflow_run_router, dependencies=protected_backend)

@app.get("/health")
async def health():
    return {"status": "ok", "app": settings.APP_NAME, "env": settings.APP_ENV}


@app.get("/ready")
async def readiness():
    checks = {}
    for name, engine in (
        ("postgres", postgres_engine),
        ("mysql", mysql_engine),
    ):
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            checks[name] = "ok"
        except Exception:
            logger.exception(f"[readiness] {name} check failed")
            checks[name] = "unavailable"

    try:
        if not await redis_client.ping():
            raise RuntimeError("Redis ping returned false")
        checks["redis"] = "ok"
    except Exception:
        logger.exception("[readiness] redis check failed")
        checks["redis"] = "unavailable"

    ready = all(status == "ok" for status in checks.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "not_ready", "checks": checks},
    )


@app.get("/metrics", dependencies=protected_backend)
async def metrics():
    payload, content_type = metrics_payload()
    return Response(content=payload, media_type=content_type)