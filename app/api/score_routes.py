from fastapi import APIRouter, Depends, Header, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.workflow_execution import enqueue_manual_workflow
from app.database.session import get_postgres_session
from app.services.final_scoring_service import FinalScoringService

from app.core.token_budget import (
    DAILY_TOKEN_LIMIT,
    get_remaining_budget,
    get_used_today,
)
from app.core.auth import require_scope

router = APIRouter(tags=["scoring"])



@router.post(
    "/generate-score/{job_id}",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Generate rule score",
    description="Queues rule scoring. Requires a key with scope 'read_write'.",
    dependencies=[Depends(require_scope("read_write"))],
)
async def generate_score(
    job_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "generate_rule_score",
        {"job_id": job_id},
        idempotency_key=idempotency_key,
    )



@router.post(
    "/generate-semantic-score/{job_id}",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Generate semantic score",
    description="Queues semantic scoring. Requires a key with scope 'read_write'.",
    dependencies=[Depends(require_scope("read_write"))],
)
async def generate_semantic_score(
    job_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "generate_semantic_score",
        {"job_id": job_id},
        idempotency_key=idempotency_key,
    )

@router.post(
    "/finalize-score/{job_id}",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Finalize score",
    description="Queues score finalization. Requires a key with scope 'read_write'.",
    dependencies=[Depends(require_scope("read_write"))],
)
async def finalize_score(
    job_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return await enqueue_manual_workflow(
        "finalize_score",
        {"job_id": job_id},
        idempotency_key=idempotency_key,
    )



@router.get(
    "/jobs/{job_id}/candidates",
    summary="Get ranked candidates",
    description="Read access endpoint for candidate rankings. Requires a key with scope 'read' or 'read_write'.",
)
async def get_ranked_candidates(
    job_id: int,
    page: int = 1,
    page_size: int = 20,
    min_score: float | None = None,
    sort_by: str = "overall_score",
    sort_order: str = "desc",
    db: AsyncSession = Depends(get_postgres_session),
):
    service = FinalScoringService(db)
    return await service.get_ranked_candidates(
        job_id, page, page_size, min_score, sort_by, sort_order
    )
    


@router.get(
    "/groq-budget",
    summary="Get Groq budget status",
    description="Read access endpoint for token budget status. Requires a key with scope 'read' or 'read_write'.",
)
async def get_groq_budget_status():
    used = get_used_today()
    remaining = get_remaining_budget()
    return {
        "daily_limit": DAILY_TOKEN_LIMIT,
        "used_today": used,
        "remaining": remaining,
        "percent_used": round((used / DAILY_TOKEN_LIMIT) * 100, 1) if DAILY_TOKEN_LIMIT else 0,
    }