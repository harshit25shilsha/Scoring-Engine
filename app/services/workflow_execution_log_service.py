from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.config.logging import logger
from app.database.models import WorkflowExecutionLog
from app.database.postgres import PostgresSessionLocal


async def start_scheduler_execution(
    started_at: datetime,
    details: dict[str, Any],
) -> int | None:
    try:
        async with PostgresSessionLocal() as db:
            log_entry = WorkflowExecutionLog(
                trigger_source="scheduler",
                started_at=started_at,
                status="running",
                details=details,
            )
            db.add(log_entry)
            await db.commit()
            return log_entry.id
    except SQLAlchemyError:
        logger.exception("[scheduler-monitor] failed to write execution start")
        return None


async def update_scheduler_execution(
    execution_id: int | None,
    *,
    status: str,
    details: dict[str, Any],
    completed_at: datetime | None = None,
    error: str | None = None,
) -> None:
    if execution_id is None:
        return

    try:
        async with PostgresSessionLocal() as db:
            log_entry = await db.get(WorkflowExecutionLog, execution_id)
            if log_entry is None:
                logger.error(
                    f"[scheduler-monitor] execution log {execution_id} disappeared"
                )
                return
            log_entry.status = status
            log_entry.details = details
            log_entry.error = error
            if completed_at is not None:
                log_entry.completed_at = completed_at
            await db.commit()
    except SQLAlchemyError:
        logger.exception(
            f"[scheduler-monitor] failed to update execution log {execution_id}"
        )


async def record_scheduler_execution(
    *,
    status: str,
    started_at: datetime,
    details: dict[str, Any],
    error: str | None = None,
) -> None:
    try:
        async with PostgresSessionLocal() as db:
            db.add(
                WorkflowExecutionLog(
                    trigger_source="scheduler",
                    started_at=started_at,
                    completed_at=datetime.now(timezone.utc),
                    status=status,
                    details=details,
                    error=error,
                )
            )
            await db.commit()
    except SQLAlchemyError:
        logger.exception(
            f"[scheduler-monitor] failed to write {status} execution outcome"
        )
