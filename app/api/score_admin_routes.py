from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.workflow_execution import enqueue_manual_workflow
from app.database.session import get_postgres_session
from app.database.models import ApiKey
from app.core.auth import require_admin_scope, require_scope
from app.core.token_budget import has_sufficient_budget, get_remaining_budget
from app.services.final_scoring_service import FinalScoringService
from app.schemas.score_override import ScoreOverrideRequest



router = APIRouter(tags=["scoring-admin"])


@router.post(
    "/jobs/{job_id}/rescore",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_scope("read_write"))],
)
async def rescore_job_now(
    job_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    if not has_sufficient_budget():
        remaining = get_remaining_budget()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Insufficient Groq token budget remaining today ({remaining} tokens). Try again tomorrow.",
        )

    return await enqueue_manual_workflow(
        "rescore_job",
        {"job_id": job_id},
        idempotency_key=idempotency_key,
    )


@router.patch("/candidate/{candidate_id}/scores/{job_id}")
async def override_score(
    candidate_id: int,
    job_id: int,
    payload: ScoreOverrideRequest,
    key_row: ApiKey = Depends(require_admin_scope),
    db: AsyncSession = Depends(get_postgres_session),
):
    final_service = FinalScoringService(db)
    result = await final_service.override_candidate_score(
        candidate_id=candidate_id,
        job_id=job_id,
        override_score=payload.override_score,
        note=payload.note,
        overridden_by=key_row.name,
    )

    if result["status"] == "not_found":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No score found for candidate={candidate_id} job={job_id}",
        )

    return result