from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import JobRaw


async def is_job_posted(db: AsyncSession, job_id: int) -> bool:
    eligible = await db.scalar(
        select(
            JobRaw.job_status.is_(True)
            & (JobRaw.jobs_posted_status == "POSTED")
        ).where(
            JobRaw.job_id == job_id
        )
    )
    return bool(eligible)
