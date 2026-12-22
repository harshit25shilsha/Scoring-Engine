from fastapi import APIRouter, Header, status

from app.api.workflow_execution import enqueue_manual_workflow

router = APIRouter(prefix="/process-resume", tags=["resume-processing"])


@router.post("/batch", status_code=status.HTTP_202_ACCEPTED)
async def process_resume_batch(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "process_resume_batch",
        idempotency_key=idempotency_key,
    )


@router.post("/batch-parallel", status_code=status.HTTP_202_ACCEPTED)
async def process_resume_batch_parallel(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "process_resume_batch_parallel",
        idempotency_key=idempotency_key,
    )


@router.post("/{candidate_id}", status_code=status.HTTP_202_ACCEPTED)
async def process_resume(
    candidate_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "process_resume",
        {"candidate_id": candidate_id},
        idempotency_key=idempotency_key,
    )