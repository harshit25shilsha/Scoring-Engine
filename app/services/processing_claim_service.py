from collections.abc import Sequence

from sqlalchemy import ColumnElement, exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import InstrumentedAttribute

from app.config import settings
from app.database.models import (
    CandidateRaw,
    JobProcessed,
    JobRaw,
    ResumeProcessed,
)


class ProcessingClaimLost(Exception):
    """Raised when a worker attempts to finish work it no longer owns."""


async def claim_pending_resumes(
    db: AsyncSession,
    owner_id: str,
    *,
    limit: int,
    after_id: int | None = None,
) -> list[int]:
    return await _claim_pending(
        db,
        CandidateRaw,
        CandidateRaw.candidate_id,
        CandidateRaw.resume_processing_owner,
        CandidateRaw.resume_processing_claimed_at,
        (
            or_(
                CandidateRaw.resume_processed.is_(False),
                exists(
                    select(ResumeProcessed.candidate_id).where(
                        ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
                        ResumeProcessed.parse_status.in_(("PARSED_ONLY", "FAILED")),
                    )
                ),
            ),
            CandidateRaw.resume_file_url.is_not(None),
            CandidateRaw.active_status.is_(True),
            CandidateRaw.is_rejected.is_not(True),
        ),
        owner_id,
        limit=limit,
        after_id=after_id,
    )


async def claim_pending_jobs(
    db: AsyncSession,
    owner_id: str,
    *,
    limit: int,
    after_id: int | None = None,
) -> list[int]:
    return await _claim_pending(
        db,
        JobRaw,
        JobRaw.job_id,
        JobRaw.jd_processing_owner,
        JobRaw.jd_processing_claimed_at,
        (
            or_(
                JobRaw.jd_processed.is_(False),
                exists(
                    select(JobProcessed.job_id).where(
                        JobProcessed.job_id == JobRaw.job_id,
                        JobProcessed.parse_status.in_(("PARSED_ONLY", "FAILED")),
                    )
                ),
            ),
            JobRaw.job_description.is_not(None),
            JobRaw.jobs_posted_status == "POSTED",
        ),
        owner_id,
        limit=limit,
        after_id=after_id,
    )


async def claim_resume(
    db: AsyncSession, candidate_id: int, owner_id: str
) -> bool:
    return bool(
        await _claim_pending(
            db,
            CandidateRaw,
            CandidateRaw.candidate_id,
            CandidateRaw.resume_processing_owner,
            CandidateRaw.resume_processing_claimed_at,
            (
                CandidateRaw.candidate_id == candidate_id,
                CandidateRaw.resume_file_url.is_not(None),
                CandidateRaw.active_status.is_(True),
                CandidateRaw.is_rejected.is_not(True),
            ),
            owner_id,
            limit=1,
        )
    )


async def claim_job(
    db: AsyncSession,
    job_id: int,
    owner_id: str,
    *,
    pending_only: bool = False,
) -> bool:
    conditions = [
        JobRaw.job_id == job_id,
        JobRaw.job_description.is_not(None),
        JobRaw.jobs_posted_status == "POSTED",
    ]
    if pending_only:
        conditions.append(
            or_(
                JobRaw.jd_processed.is_(False),
                exists(
                    select(JobProcessed.job_id).where(
                        JobProcessed.job_id == JobRaw.job_id,
                        JobProcessed.parse_status.in_(("PARSED_ONLY", "FAILED")),
                    )
                ),
            )
        )
    return bool(
        await _claim_pending(
            db,
            JobRaw,
            JobRaw.job_id,
            JobRaw.jd_processing_owner,
            JobRaw.jd_processing_claimed_at,
            conditions,
            owner_id,
            limit=1,
        )
    )


async def owns_resume_claim(
    db: AsyncSession, candidate_id: int, owner_id: str
) -> bool:
    result = await db.execute(
        select(CandidateRaw.candidate_id).where(
            CandidateRaw.candidate_id == candidate_id,
            CandidateRaw.resume_processing_owner == owner_id,
        )
    )
    return result.scalar_one_or_none() is not None


async def owns_job_claim(db: AsyncSession, job_id: int, owner_id: str) -> bool:
    result = await db.execute(
        select(JobRaw.job_id).where(
            JobRaw.job_id == job_id,
            JobRaw.jd_processing_owner == owner_id,
        )
    )
    return result.scalar_one_or_none() is not None


async def refresh_resume_claims(
    db: AsyncSession, candidate_ids: Sequence[int], owner_id: str
) -> int:
    if not candidate_ids:
        return 0
    result = await db.execute(
        update(CandidateRaw)
        .where(
            CandidateRaw.candidate_id.in_(candidate_ids),
            CandidateRaw.resume_processing_owner == owner_id,
        )
        .values(resume_processing_claimed_at=func.now())
    )
    await db.commit()
    return result.rowcount or 0


async def refresh_job_claims(
    db: AsyncSession, job_ids: Sequence[int], owner_id: str
) -> int:
    if not job_ids:
        return 0
    result = await db.execute(
        update(JobRaw)
        .where(
            JobRaw.job_id.in_(job_ids),
            JobRaw.jd_processing_owner == owner_id,
        )
        .values(jd_processing_claimed_at=func.now())
    )
    await db.commit()
    return result.rowcount or 0


async def release_resume_claim(
    db: AsyncSession, candidate_id: int, owner_id: str
) -> bool:
    return await _release(
        db,
        CandidateRaw,
        CandidateRaw.candidate_id,
        CandidateRaw.resume_processing_owner,
        CandidateRaw.resume_processing_claimed_at,
        candidate_id,
        owner_id,
    )


async def release_job_claim(db: AsyncSession, job_id: int, owner_id: str) -> bool:
    return await _release(
        db,
        JobRaw,
        JobRaw.job_id,
        JobRaw.jd_processing_owner,
        JobRaw.jd_processing_claimed_at,
        job_id,
        owner_id,
    )


async def _claim_pending(
    db: AsyncSession,
    model: type[CandidateRaw] | type[JobRaw],
    id_column: InstrumentedAttribute[int],
    owner_column: InstrumentedAttribute[str | None],
    claimed_at_column: InstrumentedAttribute,
    conditions: Sequence[ColumnElement[bool]],
    owner_id: str,
    *,
    limit: int,
    after_id: int | None = None,
) -> list[int]:
    if limit < 1:
        raise ValueError("Claim limit must be greater than zero")

    stale_before = func.now() - text(
        "(:stale_minutes * INTERVAL '1 minute')"
    )
    claim_available = or_(
        owner_column.is_(None),
        claimed_at_column.is_(None),
        claimed_at_column < stale_before,
    )
    selection = select(id_column).where(*conditions, claim_available)
    if after_id is not None:
        selection = selection.where(id_column > after_id)

    pending = (
        selection.order_by(id_column)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .cte("pending_processing_records")
    )
    statement = (
        update(model)
        .where(id_column.in_(select(pending.c[id_column.key])))
        .values(
            {
                owner_column.key: owner_id,
                claimed_at_column.key: func.now(),
            }
        )
        .returning(id_column)
    )
    result = await db.execute(
        statement,
        {"stale_minutes": settings.PROCESSING_CLAIM_TIMEOUT_MINUTES},
    )
    claimed_ids = list(result.scalars().all())
    await db.commit()
    return claimed_ids


async def _release(
    db: AsyncSession,
    model: type[CandidateRaw] | type[JobRaw],
    id_column: InstrumentedAttribute[int],
    owner_column: InstrumentedAttribute[str | None],
    claimed_at_column: InstrumentedAttribute,
    record_id: int,
    owner_id: str,
) -> bool:
    result = await db.execute(
        update(model)
        .where(id_column == record_id, owner_column == owner_id)
        .values({owner_column.key: None, claimed_at_column.key: None})
    )
    await db.commit()
    return bool(result.rowcount)
