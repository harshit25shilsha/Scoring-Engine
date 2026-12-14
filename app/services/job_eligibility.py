from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import JobRaw


async def is_job_posted(db: AsyncSession, job_id: int) -> bool:
    status = await db.scalar(
        select(JobRaw.jobs_posted_status).where(JobRaw.job_id == job_id)
    )
    return status == "POSTED"
