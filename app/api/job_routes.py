from fastapi import APIRouter, Header, status

from app.api.workflow_execution import enqueue_manual_workflow

router = APIRouter(prefix="/process-job", tags=["job-processing"])


@router.post("/batch", status_code=status.HTTP_202_ACCEPTED)
async def process_job_batch(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "process_job_batch",
        idempotency_key=idempotency_key,
    )


@router.post("/retry-failed", status_code=status.HTTP_202_ACCEPTED)
async def retry_failed_jobs(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "retry_failed_jobs",
        idempotency_key=idempotency_key,
    )



@router.post("/{job_id}", status_code=status.HTTP_202_ACCEPTED)
async def process_job(
    job_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "process_job",
        {"job_id": job_id},
        idempotency_key=idempotency_key,
    )