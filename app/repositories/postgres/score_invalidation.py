from collections.abc import Sequence

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.observability.metrics import record_score_invalidation
from app.database.models import CandidateJobScore


async def invalidate_candidate_scores(
    db: AsyncSession, candidate_ids: Sequence[int]
) -> list[int]:
    if not candidate_ids:
        return []
    return await _invalidate_scores(
        db, CandidateJobScore.candidate_id.in_(candidate_ids)
    )


async def invalidate_job_scores(
    db: AsyncSession, job_ids: Sequence[int]
) -> list[int]:
    if not job_ids:
        return []
    return await _invalidate_scores(db, CandidateJobScore.job_id.in_(job_ids))


async def _invalidate_scores(
    db: AsyncSession, condition: ColumnElement[bool]
) -> list[int]:
    result = await db.execute(
        select(CandidateJobScore.job_id)
        .where(condition)
        .distinct()
    )
    affected_job_ids = sorted(set(result.scalars().all()))
    if not affected_job_ids:
        return []

    update_result = await db.execute(
        update(CandidateJobScore)
        .where(condition)
        .values(
            overall_score=None,
            rule_score=None,
            semantic_score=None,
            embedding_similarity=None,
            skills_score=None,
            experience_score=None,
            education_score=None,
            location_score=None,
            evidence=None,
            matched_skills=None,
            missing_skills=None,
            strengths=None,
            weaknesses=None,
            recommendation=None,
            score_source=None,
            llm_reviewed=False,
            generated_at=None,
        )
    )
    record_score_invalidation(max(update_result.rowcount or 0, 0))
    return affected_job_ids
