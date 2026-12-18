from sqlalchemy import select
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import CandidateRaw, ResumeProcessed


def candidate_eligibility_conditions(
    candidate: type[CandidateRaw] = CandidateRaw,
) -> tuple[ColumnElement[bool], ...]:
    """Return the one authoritative SQL eligibility predicate.

    ``IS TRUE`` and equality intentionally exclude NULL values.  Do not replace
    these with truthy/coalesced checks: unknown source eligibility is unsafe to
    score or rank.
    """
    return (
        candidate.active_status.is_(True),
        candidate.available_for_work.is_(True),
        candidate.profile_completeness == "COMPLETE",
    )


def candidate_eligibility_sql(table_alias: str = "candidate_raw") -> str:
    """SQL-text equivalent for the few PostgreSQL-native text queries."""
    return (
        f"{table_alias}.active_status IS TRUE "
        f"AND {table_alias}.available_for_work IS TRUE "
        f"AND {table_alias}.profile_completeness = 'COMPLETE'"
    )


def candidate_resume_ready_conditions(
    candidate: type[CandidateRaw] = CandidateRaw,
    resume: type[ResumeProcessed] = ResumeProcessed,
) -> tuple[ColumnElement[bool], ...]:
    """Require a successful extraction for the current mirrored resume."""
    return (
        candidate.resume_processed.is_(True),
        resume.parse_status == "STRUCTURED",
        resume.structured_json.is_not(None),
    )


def candidate_resume_ready_sql(
    candidate_alias: str = "candidate_raw",
    resume_alias: str = "resume_processed",
) -> str:
    return (
        f"{candidate_alias}.resume_processed IS TRUE "
        f"AND {resume_alias}.parse_status = 'STRUCTURED' "
        f"AND {resume_alias}.structured_json IS NOT NULL"
    )


async def is_candidate_resume_ready(db: AsyncSession, candidate_id: int) -> bool:
    result = await db.execute(
        select(CandidateRaw.candidate_id)
        .join(
            ResumeProcessed,
            ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
        )
        .where(
            CandidateRaw.candidate_id == candidate_id,
            *candidate_resume_ready_conditions(),
        )
    )
    return result.scalar_one_or_none() is not None


async def is_candidate_eligible(db: AsyncSession, candidate_id: int) -> bool:
    result = await db.execute(
        select(CandidateRaw.candidate_id).where(
            CandidateRaw.candidate_id == candidate_id,
            *candidate_eligibility_conditions(),
        )
    )
    return result.scalar_one_or_none() is not None
