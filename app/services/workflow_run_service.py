from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import WorkflowRun
from app.database.postgres import PostgresSessionLocal


class IdempotencyKeyConflict(ValueError):
    pass


class WorkflowProgressLeaseLost(Exception):
    pass


async def enqueue_workflow_run(
    workflow_type: str,
    payload: dict,
    *,
    trigger_source: str = "manual",
    idempotency_key: str | None = None,
) -> WorkflowRun:
    async with PostgresSessionLocal() as db:
        existing = await _find_existing(
            db,
            trigger_source=trigger_source,
            workflow_type=workflow_type,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            _validate_duplicate(existing, workflow_type, payload, idempotency_key)
            return existing

        run = WorkflowRun(
            workflow_type=workflow_type,
            trigger_source=trigger_source,
            idempotency_key=idempotency_key,
            payload=payload,
        )
        db.add(run)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            existing = await _find_existing(
                db,
                trigger_source=trigger_source,
                workflow_type=workflow_type,
                idempotency_key=idempotency_key,
            )
            if existing is None:
                raise
            _validate_duplicate(existing, workflow_type, payload, idempotency_key)
            return existing

        await db.refresh(run)
        return run


async def get_workflow_run(run_id: UUID) -> WorkflowRun | None:
    async with PostgresSessionLocal() as db:
        return await db.get(WorkflowRun, run_id)


async def update_workflow_progress(
    run_id: UUID,
    lease_token: UUID,
    *,
    current_stage: str,
    processed_count: int,
    total_count: int | None,
) -> None:
    if processed_count < 0:
        raise ValueError("processed_count must be non-negative")
    if total_count is not None and (
        total_count < 0 or processed_count > total_count
    ):
        raise ValueError("processed_count cannot exceed total_count")

    async with PostgresSessionLocal() as db:
        result = await db.execute(
            update(WorkflowRun)
            .where(
                WorkflowRun.id == run_id,
                WorkflowRun.status == "running",
                WorkflowRun.lease_token == lease_token,
            )
            .values(
                current_stage=current_stage,
                processed_count=processed_count,
                total_count=total_count,
                progress_updated_at=datetime.now(timezone.utc),
            )
        )
        if result.rowcount != 1:
            raise WorkflowProgressLeaseLost(
                "Workflow run is no longer owned."
            )
        await db.commit()


async def _find_existing(
    db: AsyncSession,
    *,
    trigger_source: str,
    workflow_type: str,
    idempotency_key: str | None,
) -> WorkflowRun | None:
    if idempotency_key is not None:
        result = await db.execute(
            select(WorkflowRun).where(WorkflowRun.idempotency_key == idempotency_key)
        )
        return result.scalar_one_or_none()

    if trigger_source == "scheduler":
        result = await db.execute(
            select(WorkflowRun).where(
                WorkflowRun.workflow_type == workflow_type,
                WorkflowRun.trigger_source == "scheduler",
                WorkflowRun.status.in_(("queued", "running")),
            )
        )
        return result.scalar_one_or_none()

    return None


def _validate_duplicate(
    existing: WorkflowRun,
    workflow_type: str,
    payload: dict,
    idempotency_key: str | None,
) -> None:
    if idempotency_key is not None and (
        existing.workflow_type != workflow_type or existing.payload != payload
    ):
        raise IdempotencyKeyConflict(
            "Idempotency-Key was already used for a different workflow request."
        )
