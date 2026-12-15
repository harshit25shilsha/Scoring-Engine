from collections.abc import Awaitable, Callable
from typing import TypeVar

from fastapi import HTTPException, status

from app.core.execution_lock import (
    ExecutionLockBusy,
    ExecutionLockLost,
    ExecutionLockUnavailable,
    run_with_execution_lock,
)

T = TypeVar("T")


async def run_manual_workflow(
    operation: Callable[[], Awaitable[T] | T],
) -> T:
    try:
        return await run_with_execution_lock(operation)
    except ExecutionLockBusy as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another sync, processing, or scoring workflow is already running.",
        ) from exc
    except (ExecutionLockLost, ExecutionLockUnavailable) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Workflow coordination is temporarily unavailable.",
        ) from exc
