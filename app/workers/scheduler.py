import asyncio
from datetime import datetime, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings
from app.config.logging import logger
from app.core.execution_lock import (
    ExecutionLockBusy,
    ExecutionLockUnavailable,
    run_with_execution_lock,
)
from app.core.redis_client import redis_client
from app.database.postgres import PostgresSessionLocal
from app.services.auto_scoring_service import AutoScoringService
from app.services.batch_processing_service import BatchProcessingService
from app.services.workflow_execution_log_service import (
    record_scheduler_execution,
    start_scheduler_execution,
    update_scheduler_execution,
)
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


async def _get_stage_completion(stage: str, now: float) -> float:
    key = f"workflow:last_completed:{stage}"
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


async def _mark_stage_completed(stage: str) -> None:
    await redis_client.set(
        f"workflow:last_completed:{stage}",
        str(await _redis_time()),
    )


async def _redis_time() -> float:
    seconds, microseconds = await redis_client.time()
    return seconds + microseconds / 1_000_000


def _execution_details(
    due_stages: list[str],
    stages: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return {"due_stages": due_stages, "stages": stages}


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


async def _run_pipeline_tick() -> None:
    started_at = datetime.now(timezone.utc)
    execution_id = None
    active_stage = None
    stages: dict[str, dict[str, Any]] = {}
    due_stages: list[str] = []

    async def save_progress(status: str = "running", error: str | None = None):
        await update_scheduler_execution(
            execution_id,
            status=status,
            details=_execution_details(due_stages, stages),
            error=error,
            completed_at=(
                datetime.now(timezone.utc) if status != "running" else None
            ),
        )

    async def save_terminal(status: str, error: str | None = None):
        if execution_id is None:
            await record_scheduler_execution(
                status=status,
                started_at=started_at,
                details=_execution_details(due_stages, stages),
                error=error,
            )
        else:
            await save_progress(status=status, error=error)

    try:
        now = await _redis_time()
        completed = {
            stage: await _get_stage_completion(stage, now)
            for stage in _STAGE_INTERVALS
        }
        due = {
            stage: now - completed_at >= _STAGE_INTERVALS[stage] * 60
            for stage, completed_at in completed.items()
        }
        due_stages = [stage for stage, is_due in due.items() if is_due]
        if not due_stages:
            return

        processing_due = due["processing"]
        scoring_due = due["scoring"]

        # A downstream stage always refreshes and processes its prerequisites first.
        run_processing = processing_due or scoring_due
        execution_id = await start_scheduler_execution(
            started_at,
            _execution_details(due_stages, stages),
        )

        active_stage = "sync"
        stages[active_stage] = {"status": "running"}
        await save_progress()
        candidate_count = await candidate_sync_service.run_incremental_sync()
        job_count = await job_sync_service.run_incremental_sync()
        await _mark_stage_completed("sync")
        stages[active_stage] = {
            "status": "completed",
            "candidates_synced": candidate_count,
            "jobs_synced": job_count,
        }
        await save_progress()
        logger.info(
            f"[scheduler] incremental sync complete | "
            f"candidates={candidate_count} jobs={job_count}"
        )
        active_stage = None

        processing_failed_ids = {"resumes": [], "jobs": []}
        processing_has_failures = False
        if run_processing:
            active_stage = "processing"
            stages[active_stage] = {"status": "running"}
            await save_progress()
            async with PostgresSessionLocal() as db:
                batch_service = BatchProcessingService(db)
                resume_summary = await batch_service.process_all_resumes()
                job_summary = await batch_service.process_all_jobs()
            processing_failed_ids = {
                "resumes": resume_summary.get("failed_ids", []),
                "jobs": job_summary.get("failed_ids", []),
            }
            processing_has_failures = any(
                summary.get("failed", 0) > 0
                for summary in (resume_summary, job_summary)
            )
            await _mark_stage_completed("processing")
            stages[active_stage] = {
                "status": "partial" if processing_has_failures else "completed",
                "resumes": _processing_summary(resume_summary),
                "jobs": _processing_summary(job_summary),
            }
            await save_progress()
            logger.info(
                f"[scheduler] auto-processing complete | "
                f"resumes={resume_summary} jobs={job_summary}"
            )
            active_stage = None

        if scoring_due:
            active_stage = "scoring"
            stages[active_stage] = {"status": "running"}
            await save_progress()
            if processing_has_failures:
                result = {
                    "status": "deferred_processing_failures",
                    "failed_ids": processing_failed_ids,
                }
                stages[active_stage] = {
                    "status": "deferred",
                    "failed_ids": processing_failed_ids,
                }
                logger.warning(
                    f"[scheduler] auto-scoring deferred until processing succeeds | "
                    f"failed_ids={processing_failed_ids}"
                )
            else:
                async with PostgresSessionLocal() as db:
                    auto_scoring_service = AutoScoringService(db)
                    result = await auto_scoring_service.run_scoring_cycle()
                score_status = result.get("status", "completed")
                stages[active_stage] = {
                    "status": (
                        "partial"
                        if score_status == "partial"
                        else "skipped"
                        if score_status.startswith("skipped")
                        else "completed"
                    ),
                    "result_status": score_status,
                    "jobs_attempted": result.get("jobs_attempted", 0),
                    "jobs_processed": result.get("jobs_processed", 0),
                    "failed_job_ids": result.get("failed_job_ids", []),
                    "skipped_job_ids": result.get("skipped_job_ids", []),
                }
            await _mark_stage_completed("scoring")
            await save_progress()
            logger.info(f"[scheduler] auto-scoring cycle complete | {result}")
            active_stage = None

        overall_status = (
            "partial"
            if any(
                stage.get("status") != "completed"
                for stage in stages.values()
            )
            else "success"
        )
        await save_progress(status=overall_status)
    except asyncio.CancelledError:
        if active_stage:
            stages[active_stage] = {
                "status": "failed",
                "error": "cancelled during shutdown",
            }
        overall_status = (
            "partial"
            if any(stage.get("status") == "completed" for stage in stages.values())
            else "failed"
        )
        await save_terminal(
            status=overall_status,
            error="Scheduler workflow was cancelled during shutdown",
        )
        logger.warning("[scheduler] active workflow cancelled during shutdown")
        raise
    except Exception as exc:
        if active_stage:
            stages[active_stage] = {
                "status": "failed",
                "error": str(exc)[:4000],
            }
        overall_status = (
            "partial"
            if any(
                stage.get("status") in ("completed", "partial")
                for stage in stages.values()
            )
            else "failed"
        )
        await save_terminal(status=overall_status, error=str(exc)[:4000])
        raise


async def run_scheduled_pipeline():
    current_task = asyncio.current_task()
    if current_task is not None:
        _active_pipeline_tasks.add(current_task)
    started_at = datetime.now(timezone.utc)
    try:
        await run_with_execution_lock(_run_pipeline_tick)
    except ExecutionLockBusy as exc:
        logger.info("[scheduler] workflow skipped; another process holds the execution lock")
        await record_scheduler_execution(
            status="skipped",
            started_at=started_at,
            details={"reason": "execution_lock_busy"},
            error=str(exc),
        )
    except ExecutionLockUnavailable as exc:
        logger.exception("[scheduler] workflow failed; execution lock unavailable")
        await record_scheduler_execution(
            status="failed",
            started_at=started_at,
            details={"reason": "execution_lock_unavailable"},
            error=str(exc),
        )
    except Exception:
        logger.exception("[scheduler] coordinated workflow failed")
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
    )

    scheduler.start()
    logger.info(
        f"[scheduler] coordinated pipeline started | "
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
