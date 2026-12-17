from sqlalchemy import select
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import CandidateRaw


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


async def is_candidate_eligible(db: AsyncSession, candidate_id: int) -> bool:
    result = await db.execute(
        select(CandidateRaw.candidate_id).where(
            CandidateRaw.candidate_id == candidate_id,
            *candidate_eligibility_conditions(),
        )
    )
    return result.scalar_one_or_none() is not None
