from fastapi import HTTPException, status

from app.schemas.workflow_run import WorkflowRunAccepted
from app.services.workflow_run_service import (
    IdempotencyKeyConflict,
    enqueue_workflow_run,
)


async def enqueue_manual_workflow(
    workflow_type: str,
    payload: dict | None = None,
    *,
    idempotency_key: str | None = None,
) -> WorkflowRunAccepted:
    if idempotency_key is not None and (
        not idempotency_key.strip() or len(idempotency_key) > 128
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key must contain 1 to 128 non-whitespace characters.",
        )

    try:
        run = await enqueue_workflow_run(
            workflow_type,
            payload or {},
            idempotency_key=idempotency_key,
        )
    except IdempotencyKeyConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    return WorkflowRunAccepted(
        run_id=run.id,
        workflow_type=run.workflow_type,
        status=run.status,
        status_url=f"/workflow-runs/{run.id}",
    )
