from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.logging import logger
from app.core.cache import invalidate_ranked_candidates_cache
from app.database.models import JobProcessed, JobRaw, JobStatusRetention

RETENTION_PERIOD = timedelta(days=1)
PURGE_BATCH_SIZE = 500


class JobRetentionService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def purge_due_jobs(self, now: datetime | None = None) -> dict:
        cutoff = (now or datetime.now(timezone.utc)) - RETENTION_PERIOD
        deleted_count = 0

        while True:
            try:
                result = await self.db.execute(
                    select(JobRaw.job_id)
                    .join(
                        JobStatusRetention,
                        JobStatusRetention.job_id == JobRaw.job_id,
                    )
                    .where(
                        JobStatusRetention.non_posted_since <= cutoff,
                        or_(
                            JobRaw.job_status.is_(False),
                            JobRaw.jobs_posted_status.is_distinct_from("POSTED"),
                        ),
                    )
                    .order_by(JobStatusRetention.non_posted_since)
                    .limit(PURGE_BATCH_SIZE)
                    .with_for_update(of=JobRaw, skip_locked=True)
                )
                job_ids = [row[0] for row in result.all()]

                if not job_ids:
                    await self.db.commit()
                    break

                await self.db.execute(
                    delete(JobProcessed).where(JobProcessed.job_id.in_(job_ids))
                )
                await self.db.execute(
                    delete(JobStatusRetention).where(
                        JobStatusRetention.job_id.in_(job_ids)
                    )
                )
                await self.db.execute(
                    delete(JobRaw)
                    .where(
                        JobRaw.job_id.in_(job_ids),
                        or_(
                            JobRaw.job_status.is_(False),
                            JobRaw.jobs_posted_status.is_distinct_from("POSTED"),
                        ),
                    )
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                logger.exception("[job retention] failed to purge expired job records")
                raise

            for job_id in job_ids:
                await invalidate_ranked_candidates_cache(job_id)
            deleted_count += len(job_ids)

        logger.info(f"[job retention] purged={deleted_count}")
        return {"jobs_deleted": deleted_count}
