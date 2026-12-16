from datetime import datetime, timezone
from typing import Sequence

from sqlalchemy import DateTime, bindparam, delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.logging import logger
from app.database.models import JobRaw, JobStatusRetention
from app.core.cache import invalidate_ranked_candidates_cache
from app.repositories.postgres.score_invalidation import invalidate_job_scores
from app.utils.coercion import to_bool

STATUS_SYNC_BATCH_SIZE = 500


class JobRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def upsert_many(self, jobs: Sequence[dict]) -> int:
        if not jobs:
            return 0

        now = datetime.now(timezone.utc)
        rows = [
            {
                "job_id": j["job_id"],
                "job_title": j.get("job_title"),
                "company_name": j.get("company_name"),
                "job_description": j.get("job_description"),
                "minimum_experience": j.get("minimum_experience"),
                "maximum_experience": j.get("maximum_experience"),
                "minimum_qualification": j.get("minimum_qualification"),
                "preffered_qualification": j.get("preffered_qualification"),
                "employment_type": j.get("employment_type"),
                "work_type": j.get("work_type"),
                "job_location": j.get("job_location"),
                "city": j.get("city"),
                "state": j.get("state"),
                "country": j.get("country"),
                "notice_period": j.get("notice_period"),
                "job_status": to_bool(j.get("job_status")),
                "jobs_posted_status": j.get("jobs_posted_status"),
                "vendor_id": j.get("vendor_id"),
                "sync_status": "SYNCED",
                "jd_processed": False,
                "last_synced_at": now,
            }
            for j in jobs
        ]

        job_ids = [row["job_id"] for row in rows]
        affected_job_ids = await invalidate_job_scores(self.db, job_ids)

        stmt = insert(JobRaw).values(rows)
        update_cols = {
            col: getattr(stmt.excluded, col)
            for col in rows[0].keys()
            if col != "job_id"
        }
        stmt = stmt.on_conflict_do_update(
            index_elements=["job_id"],
            set_=update_cols,
        )
        await self.db.execute(stmt)
        await self.db.commit()
        for job_id in affected_job_ids:
            await invalidate_ranked_candidates_cache(job_id)
        return len(rows)

    async def update_posting_statuses(self, statuses: Sequence[dict]) -> list[int]:
        if not statuses:
            return []

        updated_job_ids = []
        observed_at = datetime.now(timezone.utc)
        try:
            for offset in range(0, len(statuses), STATUS_SYNC_BATCH_SIZE):
                batch = statuses[offset : offset + STATUS_SYNC_BATCH_SIZE]
                job_ids = [row["job_id"] for row in batch]
                result = await self.db.execute(
                    select(JobRaw.job_id, JobRaw.jobs_posted_status).where(
                        JobRaw.job_id.in_(job_ids)
                    )
                )
                current_statuses = dict(result.all())
                existing_job_ids = set(current_statuses)
                changed_rows = [
                    row for row in batch
                    if row["job_id"] in current_statuses
                    and current_statuses[row["job_id"]] != row["jobs_posted_status"]
                ]

                if changed_rows:
                    await self.db.execute(
                        text("""
                            UPDATE jobs_raw
                            SET jobs_posted_status = :jobs_posted_status
                            WHERE job_id = :job_id
                        """),
                        changed_rows,
                    )
                    updated_job_ids.extend(row["job_id"] for row in changed_rows)

                posted_job_ids = [
                    row["job_id"] for row in batch
                    if row["job_id"] in existing_job_ids
                    and row["jobs_posted_status"] == "POSTED"
                ]
                if posted_job_ids:
                    await self.db.execute(
                        delete(JobStatusRetention).where(
                            JobStatusRetention.job_id.in_(posted_job_ids)
                        )
                    )

                non_posted_rows = [
                    {
                        "job_id": row["job_id"],
                        "non_posted_since": observed_at,
                    }
                    for row in batch
                    if row["job_id"] in existing_job_ids
                    and row["jobs_posted_status"] != "POSTED"
                ]
                if non_posted_rows:
                    await self.db.execute(
                        text("""
                            INSERT INTO job_status_retention (job_id, non_posted_since)
                            VALUES (:job_id, :non_posted_since)
                            ON CONFLICT (job_id) DO NOTHING
                        """).bindparams(
                            bindparam(
                                "non_posted_since",
                                type_=DateTime(timezone=True),
                            )
                        ),
                        non_posted_rows,
                    )

            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("[job status sync] failed to reconcile posting statuses")
            raise

        return updated_job_ids