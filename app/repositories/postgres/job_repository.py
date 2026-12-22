from datetime import datetime, timezone
from typing import Sequence

from sqlalchemy import DateTime, bindparam, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.logging import logger
from app.database.models import JobRaw, JobStatusRetention
from app.core.cache import invalidate_ranked_candidates_cache
from app.repositories.postgres.score_invalidation import invalidate_job_scores
from app.utils.coercion import to_bool

STATUS_SYNC_BATCH_SIZE = 500
JOB_SYNC_BATCH_SIZE = 500
JOB_PROCESSING_INPUTS = ("job_description",)
JOB_SCORING_INPUTS = (
    "job_description",
    "job_location",
    "city",
    "state",
    "country",
    "work_type",
)
JOB_SOURCE_FIELDS = (
    "job_title",
    "company_name",
    "job_description",
    "minimum_experience",
    "maximum_experience",
    "minimum_qualification",
    "preffered_qualification",
    "employment_type",
    "work_type",
    "job_location",
    "city",
    "state",
    "country",
    "notice_period",
    "job_status",
    "jobs_posted_status",
    "vendor_id",
)


class JobRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def upsert_many(self, jobs: Sequence[dict]) -> int:
        if not jobs:
            return 0

        now = datetime.now(timezone.utc)
        changed_count = 0
        invalidated_jobs: set[int] = set()
        for offset in range(0, len(jobs), JOB_SYNC_BATCH_SIZE):
            batch = jobs[offset : offset + JOB_SYNC_BATCH_SIZE]
            job_ids = [job["job_id"] for job in batch]
            result = await self.db.execute(
                select(JobRaw).where(JobRaw.job_id.in_(job_ids))
            )
            existing_by_id = {
                job.job_id: job
                for job in result.scalars().all()
            }

            rows = []
            score_changed_ids = []
            posting_status_changed_ids = []
            retention_job_ids = []
            for job in batch:
                values = {
                    "job_id": job["job_id"],
                    "job_title": job.get("job_title"),
                    "company_name": job.get("company_name"),
                    "job_description": job.get("job_description"),
                    "minimum_experience": job.get("minimum_experience"),
                    "maximum_experience": job.get("maximum_experience"),
                    "minimum_qualification": job.get("minimum_qualification"),
                    "preffered_qualification": job.get("preffered_qualification"),
                    "employment_type": job.get("employment_type"),
                    "work_type": job.get("work_type"),
                    "job_location": job.get("job_location"),
                    "city": job.get("city"),
                    "state": job.get("state"),
                    "country": job.get("country"),
                    "notice_period": job.get("notice_period"),
                    "job_status": to_bool(job.get("job_status")),
                    "jobs_posted_status": job.get("jobs_posted_status"),
                    "vendor_id": job.get("vendor_id"),
                    "sync_status": "SYNCED",
                }
                existing = existing_by_id.get(values["job_id"])
                if existing is None:
                    values["jd_processed"] = False
                    values["last_synced_at"] = now
                    rows.append(values)
                    retention_job_ids.append(values["job_id"])
                    continue

                processing_changed = any(
                    getattr(existing, field) != values[field]
                    for field in JOB_PROCESSING_INPUTS
                )
                scoring_changed = any(
                    getattr(existing, field) != values[field]
                    for field in JOB_SCORING_INPUTS
                )
                posting_status_changed = (
                    existing.jobs_posted_status != values["jobs_posted_status"]
                )
                job_status_changed = existing.job_status != values["job_status"]
                source_changed = any(
                    getattr(existing, field) != values[field]
                    for field in JOB_SOURCE_FIELDS
                )
                if (
                    source_changed
                    or processing_changed
                    or existing.sync_status != "SYNCED"
                ):
                    values["jd_processed"] = (
                        False if processing_changed else existing.jd_processed
                    )
                    values["last_synced_at"] = now
                    rows.append(values)
                if scoring_changed:
                    score_changed_ids.append(values["job_id"])
                elif posting_status_changed or job_status_changed:
                    posting_status_changed_ids.append(values["job_id"])
                if posting_status_changed or job_status_changed:
                    retention_job_ids.append(values["job_id"])

            affected_job_ids = set()
            if score_changed_ids:
                affected_job_ids.update(
                    await invalidate_job_scores(self.db, score_changed_ids)
                )
                affected_job_ids.update(score_changed_ids)
            affected_job_ids.update(posting_status_changed_ids)

            eligible_ids = [
                job["job_id"]
                for job in batch
                if (
                    job["job_id"] in retention_job_ids
                    and to_bool(job.get("job_status"))
                    and job.get("jobs_posted_status") == "POSTED"
                )
            ]
            ineligible_rows = [
                {
                    "job_id": job["job_id"],
                    "non_posted_since": now,
                }
                for job in batch
                if (
                    job["job_id"] in retention_job_ids
                    and (
                        not to_bool(job.get("job_status"))
                        or job.get("jobs_posted_status") != "POSTED"
                    )
                )
            ]

            try:
                if rows:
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
                if eligible_ids:
                    await self.db.execute(
                        delete(JobStatusRetention).where(
                            JobStatusRetention.job_id.in_(eligible_ids)
                        )
                    )
                if ineligible_rows:
                    retention_stmt = insert(JobStatusRetention).values(ineligible_rows)
                    retention_stmt = retention_stmt.on_conflict_do_nothing(
                        index_elements=["job_id"]
                    )
                    await self.db.execute(retention_stmt)
                if rows or eligible_ids or ineligible_rows:
                    await self.db.commit()
            except Exception:
                await self.db.rollback()
                logger.exception("[job sync] failed to apply source batch")
                raise

            changed_count += len(rows)
            for job_id in sorted(affected_job_ids - invalidated_jobs):
                await invalidate_ranked_candidates_cache(job_id)
                invalidated_jobs.add(job_id)

        return changed_count

    async def get_job_id_page(
        self, after_job_id: int | None, limit: int
    ) -> list[int]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        query = select(JobRaw.job_id).order_by(JobRaw.job_id)
        if after_job_id is not None:
            query = query.where(JobRaw.job_id > after_job_id)
        query = query.limit(limit)
        result = await self.db.execute(query)
        return [int(job_id) for job_id in result.scalars().all()]

    async def get_existing_ids(self, job_ids: Sequence[int]) -> set[int]:
        if not job_ids:
            return set()
        result = await self.db.execute(
            select(JobRaw.job_id).where(JobRaw.job_id.in_(job_ids))
        )
        return {int(job_id) for job_id in result.scalars().all()}

    async def get_source_missing_ids(self, job_ids: Sequence[int]) -> set[int]:
        if not job_ids:
            return set()
        result = await self.db.execute(
            select(JobRaw.job_id).where(
                JobRaw.job_id.in_(job_ids),
                JobRaw.sync_status == "SOURCE_MISSING",
            )
        )
        return {int(job_id) for job_id in result.scalars().all()}

    async def mark_source_missing(self, job_ids: Sequence[int]) -> list[int]:
        if not job_ids:
            return []

        try:
            result = await self.db.execute(
                update(JobRaw)
                .where(
                    JobRaw.job_id.in_(job_ids),
                    JobRaw.sync_status != "SOURCE_MISSING",
                )
                .values(job_status=False, sync_status="SOURCE_MISSING")
                .returning(JobRaw.job_id)
            )
            changed_job_ids = sorted(result.scalars().all())
            if changed_job_ids:
                await self.db.execute(
                    delete(JobStatusRetention).where(
                        JobStatusRetention.job_id.in_(changed_job_ids)
                    )
                )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("[job sync] failed to soft-deactivate missing source rows")
            raise
        return changed_job_ids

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
                    select(
                        JobRaw.job_id,
                        JobRaw.job_status,
                        JobRaw.jobs_posted_status,
                    ).where(
                        JobRaw.job_id.in_(job_ids)
                    )
                )
                current_statuses = {
                    job_id: (job_status, posting_status)
                    for job_id, job_status, posting_status in result.all()
                }
                existing_job_ids = set(current_statuses)
                changed_rows = [
                    {
                        "job_id": row["job_id"],
                        "job_status": to_bool(row.get("job_status")),
                        "jobs_posted_status": row.get("jobs_posted_status"),
                    }
                    for row in batch
                    if row["job_id"] in current_statuses
                    and current_statuses[row["job_id"]]
                    != (
                        to_bool(row.get("job_status")),
                        row.get("jobs_posted_status"),
                    )
                ]

                if changed_rows:
                    await self.db.execute(
                        text("""
                            UPDATE jobs_raw
                            SET job_status = :job_status,
                                jobs_posted_status = :jobs_posted_status
                            WHERE job_id = :job_id
                        """),
                        changed_rows,
                    )
                    updated_job_ids.extend(row["job_id"] for row in changed_rows)

                eligible_job_ids = [
                    row["job_id"] for row in batch
                    if (
                        row["job_id"] in existing_job_ids
                        and to_bool(row.get("job_status"))
                    )
                    and row["jobs_posted_status"] == "POSTED"
                ]
                if eligible_job_ids:
                    await self.db.execute(
                        delete(JobStatusRetention).where(
                            JobStatusRetention.job_id.in_(eligible_job_ids)
                        )
                    )

                ineligible_rows = [
                    {
                        "job_id": row["job_id"],
                        "non_posted_since": observed_at,
                    }
                    for row in batch
                    if (
                        row["job_id"] in existing_job_ids
                        and (
                            not to_bool(row.get("job_status"))
                            or row["jobs_posted_status"] != "POSTED"
                        )
                    )
                ]
                if ineligible_rows:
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
                        ineligible_rows,
                    )

            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("[job status sync] failed to reconcile posting statuses")
            raise

        return updated_job_ids