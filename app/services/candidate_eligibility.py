from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import CandidateRaw


async def is_candidate_eligible(db: AsyncSession, candidate_id: int) -> bool:
    result = await db.execute(
        select(CandidateRaw.active_status, CandidateRaw.is_rejected).where(
            CandidateRaw.candidate_id == candidate_id
        )
    )
    status = result.one_or_none()
    return (
        status is not None
        and status.active_status is True
        and status.is_rejected is not True
    )
