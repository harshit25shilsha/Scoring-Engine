import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from app.config import settings
from app.config.logging import logger
from app.core.redis_client import redis_client
from app.core.execution_lock import run_with_execution_lock
from app.observability.metrics import record_pipeline_stage
from app.database.models import WorkflowRun
from app.database.postgres import PostgresSessionLocal
from app.services.auto_scoring_service import AutoScoringService
from app.services.batch_processing_service import BatchProcessingService
from app.services.workflow_execution_log_service import (
    record_scheduler_execution,
    start_scheduler_execution,
    update_scheduler_execution,
)
from app.services.workflow_run_service import enqueue_workflow_run
from app.sync import CandidateSyncService, JobSyncService

scheduler = AsyncIOScheduler()
_active_pipeline_tasks: set[asyncio.Task] = set()

candidate_sync_service = CandidateSyncService()
job_sync_service = JobSyncService()

_STAGE_INTERVALS = {
    "sync": settings.SYNC_INTERVAL_MINUTES,
    "processing": settings.AUTO_PROCESSING_INTERVAL_MINUTES,
    "scoring": settings.AUTO_SCORING_INTERVAL_MINUTES,
}
_STAGE_RETRY_DELAY_SECONDS = 60
_STAGE_FAILURE_COUNT_TTL_SECONDS = 86400


def _stage_state_key(stage: str, state: str) -> str:
    return f"workflow:{settings.POSTGRES_DB}:{state}:{stage}"


async def _get_stage_completion(stage: str, now: float) -> float:
    key = _stage_state_key(stage, "last_completed")
    value = await redis_client.get(key)
    if value is None:
        await redis_client.set(key, str(now), nx=True)
        value = await redis_client.get(key)
    if value is None:
        raise RuntimeError(f"Could not initialize scheduler timestamp for stage '{stage}'")
    try:
        return float(value)
    except ValueError as exc:
        raise RuntimeError(f"Invalid scheduler timestamp for stage '{stage}'") from exc


def _retry_delay_seconds(stage: str, failures: int) -> float:
    """Exponential backoff from the base delay, capped at the stage's normal interval."""
    cap = max(_STAGE_RETRY_DELAY_SECONDS, _STAGE_INTERVALS[stage] * 60)
    exponent = min(max(failures - 1, 0), 10)
    return min(_STAGE_RETRY_DELAY_SECONDS * 2**exponent, cap)


async def _mark_stage_completed(stage: str) -> None:
    await redis_client.set(
        _stage_state_key(stage, "last_completed"),
        str(await _redis_time()),
    )
    await redis_client.delete(_stage_state_key(stage, "retry_after"))
    await redis_client.delete(_stage_state_key(stage, "failures"))


async def _mark_stage_failed(stage: str) -> None:
    failures_key = _stage_state_key(stage, "failures")
    failures = int(await redis_client.incr(failures_key))
    await redis_client.expire(failures_key, _STAGE_FAILURE_COUNT_TTL_SECONDS)
    retry_at = await _redis_time() + _retry_delay_seconds(stage, failures)
    await redis_client.set(_stage_state_key(stage, "retry_after"), str(retry_at))
async def _redis_time() -> float:
    seconds, microseconds = await redis_client.time()
    return seconds + microseconds / 1_000_000


async def _has_due_stages() -> bool:
    now = await _redis_time()
    for stage in _STAGE_INTERVALS:
        if await _stage_is_due(stage, now):
            return True
    return False


async def _stage_is_due(stage: str, now: float) -> bool:
    retry_after = await redis_client.get(_stage_state_key(stage, "retry_after"))
    if retry_after is not None:
        try:
            return now >= float(retry_after)
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid retry timestamp for scheduler stage '{stage}'"
            ) from exc

    completed_at = await _get_stage_completion(stage, now)
    return now - completed_at >= _STAGE_INTERVALS[stage] * 60


async def _has_active_scheduled_stage(stage: str) -> bool:
    async with PostgresSessionLocal() as db:
        result = await db.execute(
            select(WorkflowRun.id)
            .where(
                WorkflowRun.workflow_type == _STAGE_WORKFLOW_TYPES[stage],
                WorkflowRun.trigger_source == "scheduler",
                WorkflowRun.status.in_(("queued", "running")),
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None


def _processing_summary(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        key: summary.get(key, default)
        for key, default in (
            ("status", "completed"),
            ("total_pending", 0),
            ("succeeded", 0),
            ("skipped", 0),
            ("failed", 0),
            ("failed_ids", []),
        )
    }


async def _run_sync_stage() -> dict[str, Any]:
    async def sync_sources():
        candidate_count = await candidate_sync_service.run_incremental_sync()
        job_count = await job_sync_service.run_incremental_sync()
        return candidate_count, job_count

    candidate_count, job_count = await run_with_execution_lock(
        sync_sources,
        lock_name="source_sync",
    )
    return {
        "status": "completed",
        "candidates_synced": candidate_count,
        "jobs_synced": job_count,
    }


async def _run_processing_stage() -> dict[str, Any]:
    async with PostgresSessionLocal() as db:
        batch_service = BatchProcessingService(db)
        resume_summary = await batch_service.process_all_resumes_parallel_fetch()
        job_summary = await batch_service.process_all_jobs()

    has_failures = any(
        summary.get("failed", 0) > 0
        for summary in (resume_summary, job_summary)
    )
    return {
        "status": "partial" if has_failures else "completed",
        "resumes": _processing_summary(resume_summary),
        "jobs": _processing_summary(job_summary),
    }


async def _run_scoring_stage() -> dict[str, Any]:
    async with PostgresSessionLocal() as db:
        return await AutoScoringService(db).run_scoring_cycle()


_STAGE_RUNNERS = {
    "sync": _run_sync_stage,
    "processing": _run_processing_stage,
    "scoring": _run_scoring_stage,
}
_STAGE_WORKFLOW_TYPES = {
    "sync": "scheduled_sync",
    "processing": "scheduled_processing",
    "scoring": "scheduled_scoring",
}


async def _save_stage_terminal(
    execution_id: int | None,
    *,
    stage: str,
    started_at: datetime,
    status: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    details = {
        "due_stages": [stage],
        "stages": {
            stage: {
                "status": status,
                **({"result": result} if result is not None else {}),
            }
        },
    }
    completed_at = datetime.now(timezone.utc)
    if execution_id is None:
        await record_scheduler_execution(
            status=status,
            started_at=started_at,
            details=details,
            error=error,
        )
    else:
        await update_scheduler_execution(
            execution_id,
            status=status,
            details=details,
            error=error,
            completed_at=completed_at,
        )


async def _run_scheduled_stage(stage: str) -> dict[str, Any]:
    if stage not in _STAGE_RUNNERS:
        raise ValueError(f"Unknown scheduled stage: {stage}")

    started_at = datetime.now(timezone.utc)
    started = time.perf_counter()
    execution_id = await start_scheduler_execution(
        started_at,
        {"due_stages": [stage], "stages": {stage: {"status": "running"}}},
    )
    try:
        result = await _STAGE_RUNNERS[stage]()
        result_status = result.get("status", "completed")
        if (
            result_status == "completed"
            or result_status.startswith("skipped")
            or (stage == "processing" and result_status == "partial")
        ):
            await _mark_stage_completed(stage)
            execution_status = (
                "partial"
                if result_status == "partial"
                else "success"
            )
            metric_status = (
                "partial"
                if result_status == "partial"
                else "skipped"
                if result_status.startswith("skipped")
                else "succeeded"
            )
        else:
            await _mark_stage_failed(stage)
            execution_status = "partial"
            metric_status = (
                "skipped"
                if result_status.startswith("skipped")
                else "partial"
            )
        await _save_stage_terminal(
            execution_id,
            stage=stage,
            started_at=started_at,
            status=execution_status,
            result=result,
        )
        record_pipeline_stage(
            stage,
            metric_status,
            time.perf_counter() - started,
        )
        logger.info(f"[scheduler] {stage} stage complete | {result}")
        return result
    except asyncio.CancelledError:
        await _mark_stage_failed(stage)
        await _save_stage_terminal(
            execution_id,
            stage=stage,
            started_at=started_at,
            status="failed",
            error="Scheduled stage was cancelled during shutdown",
        )
        record_pipeline_stage(
            stage,
            "cancelled",
            time.perf_counter() - started,
        )
        raise
    except Exception as exc:
        await _mark_stage_failed(stage)
        await _save_stage_terminal(
            execution_id,
            stage=stage,
            started_at=started_at,
            status="failed",
            error=str(exc)[:4000],
        )
        record_pipeline_stage(
            stage,
            "failed",
            time.perf_counter() - started,
        )
        logger.exception(f"[scheduler] {stage} stage failed: {exc}")
        raise


async def _run_pipeline_tick() -> dict[str, Any]:
    now = await _redis_time()
    due = {
        stage: await _stage_is_due(stage, now)
        for stage in _STAGE_INTERVALS
    }
    due_stages = [stage for stage, is_due in due.items() if is_due]
    if not due_stages:
        return {"status": "not_due", "stages": {}}

    stages: dict[str, dict[str, Any]] = {}
    sync_blocks_downstream = False
    if due["sync"]:
        if await _has_active_scheduled_stage("sync"):
            sync_blocks_downstream = True
            stages["sync"] = {"status": "already_running"}
        else:
            try:
                run = await enqueue_workflow_run(
                    _STAGE_WORKFLOW_TYPES["sync"],
                    {},
                    trigger_source="scheduler",
                )
                sync_blocks_downstream = run.status in ("queued", "running")
                stages["sync"] = {
                    "status": run.status,
                    "run_id": str(run.id),
                }
                logger.info(f"[scheduler] sync stage queued | run_id={run.id}")
            except Exception as exc:
                sync_blocks_downstream = True
                stages["sync"] = {
                    "status": "enqueue_failed",
                    "error": str(exc)[:4000],
                }
                logger.exception("[scheduler] failed to enqueue sync stage")
    else:
        sync_blocks_downstream = await _has_active_scheduled_stage("sync")
        if sync_blocks_downstream:
            stages["sync"] = {"status": "already_running"}

    for stage in ("processing", "scoring"):
        if not due[stage]:
            continue
        if sync_blocks_downstream:
            stages[stage] = {"status": "waiting_for_sync"}
            continue
        if await _has_active_scheduled_stage(stage):
            stages[stage] = {"status": "already_running"}
            continue
        try:
            run = await enqueue_workflow_run(
                _STAGE_WORKFLOW_TYPES[stage],
                {},
                trigger_source="scheduler",
            )
            stages[stage] = {
                "status": run.status,
                "run_id": str(run.id),
            }
            logger.info(
                f"[scheduler] {stage} stage queued | run_id={run.id}"
            )
        except Exception as exc:
            stages[stage] = {
                "status": "enqueue_failed",
                "error": str(exc)[:4000],
            }
            logger.exception(f"[scheduler] failed to enqueue {stage} stage")

    status = (
        "queued"
        if any(stage.get("status") in ("queued", "running") for stage in stages.values())
        else "partial"
        if any(stage.get("status") == "enqueue_failed" for stage in stages.values())
        else "waiting_for_sync"
    )
    return {"status": status, "stages": stages}


async def run_scheduled_pipeline():
    current_task = asyncio.current_task()
    if current_task is not None:
        _active_pipeline_tasks.add(current_task)
    try:
        if not await _has_due_stages():
            return
        await _run_pipeline_tick()
    except Exception:
        logger.exception("[scheduler] failed to dispatch due stages")
    finally:
        if current_task is not None:
            _active_pipeline_tasks.discard(current_task)


def start_scheduler():
    scheduler.add_job(
        run_scheduled_pipeline,
        trigger=IntervalTrigger(minutes=1),
        id="coordinated_pipeline_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )

    scheduler.start()
    logger.info(
        f"[scheduler] independent stage dispatcher started | "
        f"sync every {settings.SYNC_INTERVAL_MINUTES} min(s), "
        f"auto-processing every {settings.AUTO_PROCESSING_INTERVAL_MINUTES} min(s), "
        f"auto-scoring every {settings.AUTO_SCORING_INTERVAL_MINUTES} min(s)"
    )


async def shutdown_scheduler():
    if scheduler.running:
        scheduler.pause()

    active_tasks = [
        task
        for task in _active_pipeline_tasks
        if task is not asyncio.current_task() and not task.done()
    ]
    if active_tasks:
        logger.info(
            f"[scheduler] waiting for {len(active_tasks)} active pipeline task(s)"
        )
        await asyncio.gather(*active_tasks, return_exceptions=True)

    if scheduler.running:
        scheduler.shutdown(wait=False)
        await asyncio.sleep(0)
    logger.info("[scheduler] stopped")
