import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi.encoders import jsonable_encoder
from sqlalchemy import and_, or_, select, update

from app.config.logging import logger
from app.core.execution_lock import (
    ExecutionLockBusy,
    ExecutionLockUnavailable,
    run_with_execution_lock,
)
from app.database.models import WorkflowRun
from app.database.mysql import mysql_engine
from app.database.postgres import PostgresSessionLocal, postgres_engine
from app.services.workflow_dispatcher import (
    WorkflowPermanentlyFailed,
    execute_workflow,
)

_POLL_INTERVAL_SECONDS = 1
_ERROR_RETRY_INTERVAL_SECONDS = 5
_LEASE_SECONDS = 90
_LEASE_RENEW_INTERVAL_SECONDS = 20
_LOCK_BUSY_RETRY_SECONDS = 5
_MAX_ATTEMPTS = 5


@dataclass(frozen=True)
class ClaimedWorkflowRun:
    run_id: UUID
    workflow_type: str
    payload: dict[str, Any]
    lease_token: UUID


class WorkflowLeaseLost(Exception):
    pass


_worker_task: asyncio.Task | None = None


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

        lease_token = uuid4()
        run.status = "running"
        run.started_at = run.started_at or now
        run.lease_token = lease_token
        run.lease_expires_at = now + timedelta(seconds=_LEASE_SECONDS)
        await db.commit()
        return ClaimedWorkflowRun(
            run_id=run.id,
            workflow_type=run.workflow_type,
            payload=run.payload,
            lease_token=lease_token,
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


async def _run_with_lease(claim: ClaimedWorkflowRun) -> Any:
    async def execute() -> Any:
        await _mark_attempt_started(claim.run_id, claim.lease_token)
        return await execute_workflow(claim.workflow_type, claim.payload)

    operation_task = asyncio.create_task(
        run_with_execution_lock(execute),
        name=f"workflow-run-{claim.run_id}",
    )
    heartbeat_task = asyncio.create_task(
        _renew_lease(claim.run_id, claim.lease_token),
        name=f"workflow-lease-{claim.run_id}",
    )
    try:
        done, _ = await asyncio.wait(
            (operation_task, heartbeat_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if heartbeat_task in done:
            await heartbeat_task
            raise WorkflowLeaseLost(f"Workflow run {claim.run_id} heartbeat stopped.")
        return await operation_task
    finally:
        for task in (operation_task, heartbeat_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(operation_task, heartbeat_task, return_exceptions=True)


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
                status="succeeded",
                result=jsonable_encoder(result),
                error=None,
                completed_at=datetime.now(timezone.utc),
                lease_token=None,
                lease_expires_at=None,
            )
        )
        if update_result.rowcount != 1:
            raise WorkflowLeaseLost(f"Workflow run {run_id} is no longer owned.")
        await db.commit()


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
        else:
            delay = min(60, 2 ** max(row.attempt_count, 1))
            row.status = "queued"
            row.available_at = now + timedelta(seconds=delay)
        await db.commit()


async def _process_run(claim: ClaimedWorkflowRun) -> None:
    try:
        result = await _run_with_lease(claim)
        await _complete_run(claim.run_id, claim.lease_token, result)
        logger.info(
            f"[workflow-queue] completed run={claim.run_id} "
            f"type={claim.workflow_type}"
        )
    except ExecutionLockBusy:
        await _requeue_run(
            claim.run_id,
            claim.lease_token,
            delay_seconds=_LOCK_BUSY_RETRY_SECONDS,
        )
    except ExecutionLockUnavailable as exc:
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
        await _fail_or_retry(
            claim.run_id,
            claim.lease_token,
            exc,
            permanent=True,
        )
        logger.error(f"[workflow-queue] permanently failed run={claim.run_id}: {exc}")
    except WorkflowLeaseLost:
        logger.exception("[workflow-queue] lost lease for run={}", claim.run_id)
    except asyncio.CancelledError:
        await _requeue_run(
            claim.run_id,
            claim.lease_token,
            delay_seconds=0,
            error="Worker stopped before the workflow completed.",
        )
        raise
    except Exception as exc:
        logger.exception(
            f"[workflow-queue] failed run={claim.run_id} "
            f"type={claim.workflow_type}"
        )
        await _fail_or_retry(claim.run_id, claim.lease_token, exc)


async def _worker_loop() -> None:
    while True:
        try:
            claim = await _claim_next_run()
            if claim is None:
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue
            await _process_run(claim)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[workflow-queue] worker loop failed")
            await asyncio.sleep(_ERROR_RETRY_INTERVAL_SECONDS)


def start_workflow_worker() -> None:
    global _worker_task
    if _worker_task is not None and not _worker_task.done():
        return
    _worker_task = asyncio.create_task(_worker_loop(), name="workflow-queue-worker")
    logger.info("[workflow-queue] worker started")


async def stop_workflow_worker() -> None:
    global _worker_task
    if _worker_task is None:
        return
    _worker_task.cancel()
    await asyncio.gather(_worker_task, return_exceptions=True)
    _worker_task = None
    logger.info("[workflow-queue] worker stopped")


async def run_workflow_worker_process() -> None:
    logger.info("[workflow-queue] standalone worker started")
    try:
        await _worker_loop()
    finally:
        await postgres_engine.dispose()
        await mysql_engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_workflow_worker_process())
