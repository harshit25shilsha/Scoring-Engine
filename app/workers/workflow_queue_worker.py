import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi.encoders import jsonable_encoder
from sqlalchemy import and_, func, or_, select, update

from app.config import settings
from app.config.logging import logger
from app.core.execution_lock import (
    ExecutionLockBusy,
    ExecutionLockUnavailable,
    run_with_execution_lock,
)
from app.core.scoring_concurrency import scoring_job_semaphore
from app.database.models import WorkflowRun
from app.database.mysql import mysql_engine
from app.database.postgres import PostgresSessionLocal, postgres_engine
from app.observability.metrics import (
    record_workflow,
    set_process_role,
    set_queue_depth,
    start_worker_metrics_server,
    stop_metrics_server,
    record_queue_wait,
)
from app.services.workflow_dispatcher import (
    WorkflowPermanentlyFailed,
    execute_workflow,
)
from app.services.workflow_run_service import (
    WorkflowProgressLeaseLost,
    update_workflow_progress,
)



_POLL_INTERVAL_SECONDS = 1
_ERROR_RETRY_INTERVAL_SECONDS = 5
_LEASE_SECONDS = 90
_LEASE_RENEW_INTERVAL_SECONDS = 20
_LOCK_BUSY_RETRY_SECONDS = 5
_MAX_ATTEMPTS = 5
_SCHEDULED_STAGE_WORKFLOWS = {
    "scheduled_sync",
    "scheduled_processing",
    "scheduled_scoring",
}


@dataclass(frozen=True)
class ClaimedWorkflowRun:
    run_id: UUID
    workflow_type: str
    payload: dict[str, Any]
    lease_token: UUID
    deadline_at: datetime | None = None


class WorkflowLeaseLost(Exception):
    pass


class WorkflowDeadlineExceeded(Exception):
    pass


_worker_tasks: set[asyncio.Task] = set()
_last_queue_metrics_update = 0.0
_QUEUE_METRICS_REFRESH_SECONDS = 10


def _execution_lock_name(workflow_type: str, payload: dict[str, Any]) -> str:
    if workflow_type.startswith("sync_"):
        return "source_sync"
    if workflow_type in {
        "generate_rule_score",
        "generate_semantic_score",
        "finalize_score",
        "rescore_job",
    } and payload.get("job_id") is not None:
        return f"scoring_job_{payload['job_id']}"
    if workflow_type == "process_resume" and payload.get("candidate_id") is not None:
        return f"resume_candidate_{payload['candidate_id']}"
    if workflow_type == "process_job" and payload.get("job_id") is not None:
        return f"process_job_{payload['job_id']}"
    return f"workflow_{workflow_type}"


async def _refresh_queue_metrics() -> None:
    global _last_queue_metrics_update
    now = time.monotonic()
    if now - _last_queue_metrics_update < _QUEUE_METRICS_REFRESH_SECONDS:
        return
    _last_queue_metrics_update = now
    async with PostgresSessionLocal() as db:
        result = await db.execute(
            select(WorkflowRun.status, func.count())
            .where(WorkflowRun.status.in_(("queued", "running")))
            .group_by(WorkflowRun.status)
        )
        depth_by_status = dict(result.all())
    set_queue_depth("queued", int(depth_by_status.get("queued", 0)))
    set_queue_depth("running", int(depth_by_status.get("running", 0)))


async def _claim_next_run() -> ClaimedWorkflowRun | None:
    now = datetime.now(timezone.utc)
    async with PostgresSessionLocal() as db:
        result = await db.execute(
            select(WorkflowRun)
            .where(
                or_(
                    and_(
                        WorkflowRun.status == "queued",
                        WorkflowRun.available_at <= now,
                    ),
                    and_(
                        WorkflowRun.status == "running",
                        WorkflowRun.lease_expires_at <= now,
                    ),
                )
            )
            .order_by(WorkflowRun.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        run = result.scalar_one_or_none()
        if run is None:
            return None

        if run.status == "running" and run.attempt_count >= _MAX_ATTEMPTS:
            run.status = "failed"
            run.error = "Worker lease expired after the maximum number of attempts."
            run.completed_at = now
            run.lease_token = None
            run.lease_expires_at = None
            await db.commit()
            return None
        
        first_claim = run.started_at is None
        wait_seconds = max((now - run.created_at).total_seconds(), 0.0)
        lease_token = uuid4()
        run.status = "running"
        run.started_at = run.started_at or now
        run.error = None
        run.lease_token = lease_token
        run.lease_expires_at = now + timedelta(seconds=_LEASE_SECONDS)
        run.deadline_at = (
            now + timedelta(seconds=settings.WORKFLOW_MAX_RUNTIME_SECONDS)
        )
        run.current_stage = run.workflow_type
        run.processed_count = 0
        run.total_count = None
        run.progress_updated_at = now
        await db.commit()
        if first_claim:
            record_queue_wait(run.workflow_type, wait_seconds)
        return ClaimedWorkflowRun(
            run_id=run.id,
            workflow_type=run.workflow_type,
            payload=run.payload,
            lease_token=lease_token,
            deadline_at=run.deadline_at,
        )


async def _mark_attempt_started(run_id: UUID, lease_token: UUID) -> None:
    async with PostgresSessionLocal() as db:
        result = await db.execute(
            update(WorkflowRun)
            .where(
                WorkflowRun.id == run_id,
                WorkflowRun.status == "running",
                WorkflowRun.lease_token == lease_token,
            )
            .values(attempt_count=WorkflowRun.attempt_count + 1)
        )
        if result.rowcount != 1:
            raise WorkflowLeaseLost(f"Workflow run {run_id} is no longer owned.")
        await db.commit()


async def _renew_lease(run_id: UUID, lease_token: UUID) -> None:
    while True:
        await asyncio.sleep(_LEASE_RENEW_INTERVAL_SECONDS)
        async with PostgresSessionLocal() as db:
            result = await db.execute(
                update(WorkflowRun)
                .where(
                    WorkflowRun.id == run_id,
                    WorkflowRun.status == "running",
                    WorkflowRun.lease_token == lease_token,
                )
                .values(
                    lease_expires_at=datetime.now(timezone.utc)
                    + timedelta(seconds=_LEASE_SECONDS)
                )
            )
            if result.rowcount != 1:
                await db.rollback()
                raise WorkflowLeaseLost(f"Workflow run {run_id} lease was lost.")
            await db.commit()


async def _update_run_progress(
    run_id: UUID,
    lease_token: UUID,
    current_stage: str,
    processed_count: int,
    total_count: int | None,
) -> None:
    try:
        await update_workflow_progress(
            run_id,
            lease_token,
            current_stage=current_stage,
            processed_count=processed_count,
            total_count=total_count,
        )
    except WorkflowProgressLeaseLost as exc:
        raise WorkflowLeaseLost(str(exc)) from exc


async def _run_with_lease(claim: ClaimedWorkflowRun) -> Any:
    async def execute() -> Any:
        await _mark_attempt_started(claim.run_id, claim.lease_token)
        if claim.workflow_type in _SCHEDULED_STAGE_WORKFLOWS:
            return await execute_workflow(
                claim.workflow_type,
                claim.payload,
            )
        if claim.workflow_type in {
            "generate_rule_score",
            "generate_semantic_score",
            "finalize_score",
            "rescore_job",
        }:
            async with scoring_job_semaphore():
                return await execute_workflow(
                    claim.workflow_type,
                    claim.payload,
                    progress_callback=lambda stage, processed, total: _update_run_progress(
                        claim.run_id,
                        claim.lease_token,
                        stage,
                        processed,
                        total,
                    ),
                )
        return await execute_workflow(
            claim.workflow_type,
            claim.payload,
            progress_callback=lambda stage, processed, total: _update_run_progress(
                claim.run_id,
                claim.lease_token,
                stage,
                processed,
                total,
            ),
        )

    operation = (
        execute()
        if claim.workflow_type in _SCHEDULED_STAGE_WORKFLOWS
        else run_with_execution_lock(
            execute,
            lock_name=_execution_lock_name(claim.workflow_type, claim.payload),
        )
    )
    operation_task = asyncio.create_task(
        operation,
        name=f"workflow-run-{claim.run_id}",
    )
    heartbeat_task = asyncio.create_task(
        _renew_lease(claim.run_id, claim.lease_token),
        name=f"workflow-lease-{claim.run_id}",
    )
    deadline_task = None
    if claim.deadline_at is not None:
        deadline_seconds = max(
            (claim.deadline_at - datetime.now(timezone.utc)).total_seconds(),
            0.0,
        )
        deadline_task = asyncio.create_task(
            asyncio.sleep(deadline_seconds),
            name=f"workflow-deadline-{claim.run_id}",
        )
    try:
        tasks = (operation_task, heartbeat_task)
        if deadline_task is not None:
            tasks += (deadline_task,)
        done, _ = await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if deadline_task is not None and deadline_task in done:
            raise WorkflowDeadlineExceeded(
                f"Workflow run {claim.run_id} exceeded its runtime deadline."
            )
        if heartbeat_task in done:
            await heartbeat_task
            raise WorkflowLeaseLost(f"Workflow run {claim.run_id} heartbeat stopped.")
        return await operation_task
    finally:
        for task in (operation_task, heartbeat_task, deadline_task):
            if task is None:
                continue
            if not task.done():
                task.cancel()
        await asyncio.gather(
            operation_task,
            heartbeat_task,
            *(task for task in (deadline_task,) if task is not None),
            return_exceptions=True,
        )


async def _complete_run(
    run_id: UUID,
    lease_token: UUID,
    result: Any,
) -> None:
    async with PostgresSessionLocal() as db:
        update_result = await db.execute(
            update(WorkflowRun)
            .where(
                WorkflowRun.id == run_id,
                WorkflowRun.status == "running",
                WorkflowRun.lease_token == lease_token,
            )
            .values(
                status=_terminal_run_status(result),
                result=jsonable_encoder(result),
                error=None,
                completed_at=datetime.now(timezone.utc),
                current_stage="completed",
                progress_updated_at=datetime.now(timezone.utc),
                lease_token=None,
                lease_expires_at=None,
            )
        )
        if update_result.rowcount != 1:
            raise WorkflowLeaseLost(f"Workflow run {run_id} is no longer owned.")
        await db.commit()


def _terminal_run_status(result: Any) -> str:
    if isinstance(result, dict) and result.get("status") == "partial":
        return "partial"
    return "succeeded"


async def _requeue_run(
    run_id: UUID,
    lease_token: UUID,
    *,
    delay_seconds: int,
    error: str | None = None,
) -> None:
    async with PostgresSessionLocal() as db:
        await db.execute(
            update(WorkflowRun)
            .where(
                WorkflowRun.id == run_id,
                WorkflowRun.status == "running",
                WorkflowRun.lease_token == lease_token,
            )
            .values(
                status="queued",
                available_at=datetime.now(timezone.utc)
                + timedelta(seconds=delay_seconds),
                lease_token=None,
                lease_expires_at=None,
                error=error,
                current_stage="queued",
                progress_updated_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()


async def _fail_or_retry(
    run_id: UUID,
    lease_token: UUID,
    error: Exception,
    *,
    permanent: bool = False,
) -> None:
    async with PostgresSessionLocal() as db:
        result = await db.execute(
            select(WorkflowRun)
            .where(
                WorkflowRun.id == run_id,
                WorkflowRun.status == "running",
                WorkflowRun.lease_token == lease_token,
            )
            .with_for_update()
        )
        row = result.scalar_one_or_none()
        if row is None:
            return
        now = datetime.now(timezone.utc)
        row.error = str(error)[:4000]
        row.lease_token = None
        row.lease_expires_at = None
        if permanent or row.attempt_count >= _MAX_ATTEMPTS:
            row.status = "failed"
            row.completed_at = now
            row.current_stage = "failed"
        else:
            delay = min(60, 2 ** max(row.attempt_count, 1))
            row.status = "queued"
            row.available_at = now + timedelta(seconds=delay)
            row.current_stage = "queued"
        row.progress_updated_at = now
        await db.commit()


async def _process_run(claim: ClaimedWorkflowRun) -> None:
    started_at = time.perf_counter()
    outcome = "error"
    logger.info(
        f"[workflow-queue] claimed run={claim.run_id} "
        f"type={claim.workflow_type}"
    )
    try:
        result = await _run_with_lease(claim)
        await _complete_run(claim.run_id, claim.lease_token, result)
        result_status = result.get("status") if isinstance(result, dict) else None
        outcome = (
            "partial"
            if result_status == "partial"
            else "skipped"
            if isinstance(result_status, str) and result_status.startswith("skipped")
            else "succeeded"
        )
        logger.info(
            f"[workflow-queue] {outcome} run={claim.run_id} "
            f"type={claim.workflow_type}"
        )
    except ExecutionLockBusy as exc:
        outcome = "busy"
        logger.warning(
            f"[workflow-queue] run={claim.run_id} waiting for execution lock: {exc}"
        )
        await _requeue_run(
            claim.run_id,
            claim.lease_token,
            delay_seconds=_LOCK_BUSY_RETRY_SECONDS,
        )
    except ExecutionLockUnavailable as exc:
        outcome = "coordination_unavailable"
        logger.warning(
            f"[workflow-queue] coordination unavailable for run={claim.run_id}: {exc}"
        )
        await _requeue_run(
            claim.run_id,
            claim.lease_token,
            delay_seconds=10,
            error=str(exc),
        )
    except WorkflowPermanentlyFailed as exc:
        outcome = "failed"
        await _fail_or_retry(
            claim.run_id,
            claim.lease_token,
            exc,
            permanent=True,
        )
        logger.error(f"[workflow-queue] permanently failed run={claim.run_id}: {exc}")
    except WorkflowLeaseLost:
        outcome = "lease_lost"
        logger.exception("[workflow-queue] lost lease for run={}", claim.run_id)
    except WorkflowDeadlineExceeded as exc:
        outcome = "failed"
        await _fail_or_retry(
            claim.run_id,
            claim.lease_token,
            exc,
            permanent=True,
        )
        logger.error(
            f"[workflow-queue] runtime deadline exceeded for run={claim.run_id}: {exc}"
        )
    except asyncio.CancelledError:
        outcome = "cancelled"
        await _requeue_run(
            claim.run_id,
            claim.lease_token,
            delay_seconds=0,
            error="Worker stopped before the workflow completed.",
        )
        logger.warning(
            f"[workflow-queue] requeued run={claim.run_id} "
            "after worker shutdown"
        )
        raise
    except Exception as exc:
        logger.exception(
            f"[workflow-queue] failed run={claim.run_id} "
            f"type={claim.workflow_type}"
        )
        await _fail_or_retry(claim.run_id, claim.lease_token, exc)
    finally:
        record_workflow(
            claim.workflow_type,
            outcome,
            time.perf_counter() - started_at,
        )


async def _worker_loop(worker_id: int) -> None:
    while True:
        try:
            try:
                await _refresh_queue_metrics()
            except Exception:
                logger.exception("[workflow-queue] queue metrics refresh failed")
            claim = await _claim_next_run()
            if claim is None:
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue
            await _process_run(claim)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"[workflow-queue] worker={worker_id} loop failed")
            await asyncio.sleep(_ERROR_RETRY_INTERVAL_SECONDS)


def start_workflow_worker() -> None:
    global _worker_tasks
    if any(not task.done() for task in _worker_tasks):
        return
    _worker_tasks = {
        asyncio.create_task(
            _worker_loop(worker_id),
            name=f"workflow-queue-worker-{worker_id}",
        )
        for worker_id in range(settings.WORKFLOW_WORKER_CONCURRENCY)
    }
    logger.info(
        f"[workflow-queue] workers started "
        f"count={settings.WORKFLOW_WORKER_CONCURRENCY}"
    )


async def stop_workflow_worker() -> None:
    global _worker_tasks
    if not _worker_tasks:
        return
    for task in _worker_tasks:
        task.cancel()
    await asyncio.gather(*_worker_tasks, return_exceptions=True)
    _worker_tasks.clear()
    logger.info("[workflow-queue] worker stopped")


async def run_workflow_worker_process() -> None:
    logger.info("[workflow-queue] standalone worker started")
    set_process_role("worker")
    metrics_server = None
    try:
        metrics_server = start_worker_metrics_server()
        start_workflow_worker()
        await asyncio.gather(*_worker_tasks)
    finally:
        await stop_workflow_worker()
        if metrics_server is not None:
            server, thread = metrics_server
            stop_metrics_server(server, thread)
        await postgres_engine.dispose()
        await mysql_engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_workflow_worker_process())
