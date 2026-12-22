from fastapi import APIRouter, Header, status

from app.api.workflow_execution import enqueue_manual_workflow

router = APIRouter(prefix="/sync", tags=["sync"])


# Initial Migration (one-time, internal/admin)

@router.post(
    "/initial/candidates",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Initial candidate sync",
    description="Queues an initial candidate sync. Requires a 'read_write' key.",
)
async def sync_initial_candidates(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "sync_initial_candidates",
        idempotency_key=idempotency_key,
    )


@router.post(
    "/initial/jobs",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Initial job sync",
    description="Queues an initial job sync. Requires a 'read_write' key.",
)
async def sync_initial_jobs(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "sync_initial_jobs",
        idempotency_key=idempotency_key,
    )


@router.post(
    "/initial/all",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Initial full sync",
    description="Queues an initial candidate and job sync. Requires a 'read_write' key.",
)
async def sync_initial_all(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "sync_initial_all",
        idempotency_key=idempotency_key,
    )


# Incremental Sync (manual trigger; scheduler calls same services)

@router.post(
    "/incremental/candidates",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Incremental candidate sync",
    description="Queues an incremental candidate sync. Requires a 'read_write' key.",
)
async def sync_incremental_candidates(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "sync_incremental_candidates",
        idempotency_key=idempotency_key,
    )


@router.post(
    "/incremental/jobs",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Incremental job sync",
    description="Queues an incremental job sync. Requires a 'read_write' key.",
)
async def sync_incremental_jobs(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "sync_incremental_jobs",
        idempotency_key=idempotency_key,
    )


@router.post(
    "/incremental/all",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Incremental full sync",
    description="Queues an incremental candidate and job sync. Requires a 'read_write' key.",
)
async def sync_incremental_all(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "sync_incremental_all",
        idempotency_key=idempotency_key,
    )