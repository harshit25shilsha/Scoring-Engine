from datetime import datetime, timezone
from typing import Sequence

from sqlalchemy import bindparam, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import invalidate_ranked_candidates_cache
from app.config.logging import logger
from app.database.models import CandidateJobScore, CandidateRaw, ResumeProcessed
from app.repositories.postgres.score_invalidation import invalidate_candidate_scores
from app.utils.coercion import to_bool, to_int

CANDIDATE_STATUS_SYNC_BATCH_SIZE = 500
CANDIDATE_SYNC_BATCH_SIZE = 500
CANDIDATE_PROCESSING_INPUTS = ("resume_file_name", "resume_file_url")
CANDIDATE_SCORING_INPUTS = ("city", "state", "country", "current_designation", "overview")
CANDIDATE_ELIGIBILITY_INPUTS = (
    "active_status",
    "is_rejected",
    "available_for_work",
    "profile_completeness",
)
CANDIDATE_SOURCE_FIELDS = (
    "first_name",
    "last_name",
    "email",
    "current_designation",
    "currently_working_company_name",
    "key_experience",
    "key_experience_in_month",
    "overview",
    "resume_file_name",
    "resume_file_url",
    "city",
    "state",
    "country",
    "active_status",
    "is_rejected",
    "available_for_work",
    "profile_completeness",
    "candidate_type",
    "vendor_id",
)


class CandidateRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def upsert_many(self, candidates: Sequence[dict]) -> int:
        if not candidates:
            return 0

        now = datetime.now(timezone.utc)
        changed_count = 0
        invalidated_jobs: set[int] = set()
        for offset in range(0, len(candidates), CANDIDATE_SYNC_BATCH_SIZE):
            batch = candidates[offset : offset + CANDIDATE_SYNC_BATCH_SIZE]
            candidate_ids = [candidate["candidate_id"] for candidate in batch]
            result = await self.db.execute(
                select(CandidateRaw).where(CandidateRaw.candidate_id.in_(candidate_ids))
            )
            existing_by_id = {
                candidate.candidate_id: candidate
                for candidate in result.scalars().all()
            }

            rows = []
            score_changed_ids = []
            eligibility_changed_ids = []
            for candidate in batch:
                values = {
                    "candidate_id": candidate["candidate_id"],
                    "first_name": candidate.get("first_name"),
                    "last_name": candidate.get("last_name"),
                    "email": candidate.get("email"),
                    "current_designation": candidate.get("current_designation"),
                    "currently_working_company_name": candidate.get(
                        "currently_working_company_name"
                    ),
                    "key_experience": candidate.get("key_experience"),
                    "key_experience_in_month": to_int(
                        candidate.get("key_experience_in_month")
                    ),
                    "overview": candidate.get("overview"),
                    "resume_file_name": candidate.get("resume_file_name"),
                    "resume_file_url": candidate.get("resume_file_url"),
                    "city": candidate.get("city"),
                    "state": candidate.get("state"),
                    "country": candidate.get("country"),
                    "active_status": to_bool(candidate.get("active_status")),
                    "is_rejected": to_bool(candidate.get("is_rejected")),
                    "available_for_work": (
                        to_bool(candidate["available_for_work"])
                        if candidate.get("available_for_work") is not None else None
                    ),
                    "profile_completeness": candidate.get("profile_completeness"),
                    "candidate_type": candidate.get("candidate_type"),
                    "vendor_id": candidate.get("vendor_id"),
                    "sync_status": "SYNCED",
                }
                existing = existing_by_id.get(values["candidate_id"])
                if existing is None:
                    values["resume_processed"] = False
                    values["last_synced_at"] = now
                    rows.append(values)
                    continue

                processing_changed = any(
                    getattr(existing, field) != values[field]
                    for field in CANDIDATE_PROCESSING_INPUTS
                )
                scoring_changed = processing_changed or any(
                    getattr(existing, field) != values[field]
                    for field in CANDIDATE_SCORING_INPUTS
                )
                eligibility_changed = any(
                    getattr(existing, field) != values[field]
                    for field in CANDIDATE_ELIGIBILITY_INPUTS
                )
                source_changed = any(
                    getattr(existing, field) != values[field]
                    for field in CANDIDATE_SOURCE_FIELDS
                )
                if (
                    source_changed
                    or processing_changed
                    or existing.sync_status != "SYNCED"
                ):
                    values["resume_processed"] = (
                        False if processing_changed else existing.resume_processed
                    )
                    values["last_synced_at"] = now
                    rows.append(values)
                if scoring_changed:
                    score_changed_ids.append(values["candidate_id"])
                elif eligibility_changed:
                    eligibility_changed_ids.append(values["candidate_id"])

            affected_job_ids = set()
            if score_changed_ids:
                affected_job_ids.update(
                    await invalidate_candidate_scores(self.db, score_changed_ids)
                )
            if eligibility_changed_ids:
                score_jobs = await self.db.execute(
                    select(CandidateJobScore.job_id)
                    .where(CandidateJobScore.candidate_id.in_(eligibility_changed_ids))
                    .distinct()
                )
                affected_job_ids.update(score_jobs.scalars().all())

            try:
                if rows:
                    stmt = insert(CandidateRaw).values(rows)
                    update_cols = {
                        col: getattr(stmt.excluded, col)
                        for col in rows[0].keys()
                        if col != "candidate_id"
                    }
                    stmt = stmt.on_conflict_do_update(
                        index_elements=["candidate_id"],
                        set_=update_cols,
                    )
                    await self.db.execute(stmt)
                if rows or affected_job_ids:
                    await self.db.commit()
            except Exception:
                await self.db.rollback()
                logger.exception("[candidate sync] failed to apply source batch")
                raise

            changed_count += len(rows)
            for job_id in sorted(affected_job_ids - invalidated_jobs):
                await invalidate_ranked_candidates_cache(job_id)
                invalidated_jobs.add(job_id)

        return changed_count

    async def get_candidate_id_page(
        self, after_candidate_id: int | None, limit: int
    ) -> list[int]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        query = select(CandidateRaw.candidate_id).order_by(CandidateRaw.candidate_id)
        if after_candidate_id is not None:
            query = query.where(CandidateRaw.candidate_id > after_candidate_id)
        query = query.limit(limit)
        result = await self.db.execute(query)
        return [int(candidate_id) for candidate_id in result.scalars().all()]

    async def get_existing_ids(self, candidate_ids: Sequence[int]) -> set[int]:
        if not candidate_ids:
            return set()
        result = await self.db.execute(
            select(CandidateRaw.candidate_id).where(
                CandidateRaw.candidate_id.in_(candidate_ids)
            )
        )
        return {int(candidate_id) for candidate_id in result.scalars().all()}

    async def get_resume_source_page(
        self, after_candidate_id: int | None, limit: int
    ) -> list[tuple[int, str, str | None, str | None, str]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        query = (
            select(
                CandidateRaw.candidate_id,
                CandidateRaw.resume_file_url,
                CandidateRaw.resume_file_name,
                ResumeProcessed.resume_source_fingerprint,
                ResumeProcessed.parse_status,
            )
            .join(
                ResumeProcessed,
                ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
            )
            .where(
                CandidateRaw.resume_processed.is_(True),
                CandidateRaw.active_status.is_(True),
                CandidateRaw.resume_file_url.is_not(None),
            )
            .order_by(CandidateRaw.candidate_id)
        )
        if after_candidate_id is not None:
            query = query.where(CandidateRaw.candidate_id > after_candidate_id)
        result = await self.db.execute(query.limit(limit))
        return [
            (
                int(row.candidate_id),
                row.resume_file_url,
                row.resume_file_name,
                row.resume_source_fingerprint,
                row.parse_status,
            )
            for row in result.all()
        ]

    async def mark_resume_source_changed(
        self, candidate_ids: Sequence[int]
    ) -> list[int]:
        if not candidate_ids:
            return []
        try:
            await self.db.execute(
                update(CandidateRaw)
                .where(
                    CandidateRaw.candidate_id.in_(candidate_ids),
                    CandidateRaw.resume_processed.is_(True),
                )
                .values(resume_processed=False)
            )
            affected_job_ids = await invalidate_candidate_scores(
                self.db, candidate_ids
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("[candidate sync] failed to flag changed S3 resumes")
            raise
        return affected_job_ids

    async def get_source_missing_ids(self, candidate_ids: Sequence[int]) -> set[int]:
        if not candidate_ids:
            return set()
        result = await self.db.execute(
            select(CandidateRaw.candidate_id).where(
                CandidateRaw.candidate_id.in_(candidate_ids),
                CandidateRaw.sync_status == "SOURCE_MISSING",
            )
        )
        return {int(candidate_id) for candidate_id in result.scalars().all()}

    async def mark_source_missing(self, candidate_ids: Sequence[int]) -> list[int]:
        if not candidate_ids:
            return []

        result = await self.db.execute(
            select(CandidateJobScore.job_id)
            .where(CandidateJobScore.candidate_id.in_(candidate_ids))
            .distinct()
        )
        affected_job_ids = sorted(set(result.scalars().all()))
        try:
            await self.db.execute(
                text("""
                    UPDATE candidate_raw
                    SET active_status = false,
                        sync_status = 'SOURCE_MISSING'
                    WHERE candidate_id IN :candidate_ids
                      AND sync_status != 'SOURCE_MISSING'
                """).bindparams(bindparam("candidate_ids", expanding=True)),
                {"candidate_ids": list(candidate_ids)},
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("[candidate sync] failed to soft-deactivate missing source rows")
            raise
        return affected_job_ids

    async def update_active_statuses(self, statuses: Sequence[dict]) -> list[int]:
        if not statuses:
            return []

        affected_job_ids = set()
        try:
            for offset in range(0, len(statuses), CANDIDATE_STATUS_SYNC_BATCH_SIZE):
                batch = statuses[offset : offset + CANDIDATE_STATUS_SYNC_BATCH_SIZE]
                candidate_ids = [row["candidate_id"] for row in batch]
                result = await self.db.execute(
                    select(
                        CandidateRaw.candidate_id,
                        CandidateRaw.active_status,
                        CandidateRaw.is_rejected,
                        CandidateRaw.available_for_work,
                        CandidateRaw.profile_completeness,
                    ).where(CandidateRaw.candidate_id.in_(candidate_ids))
                )
                current_statuses = {
                    row.candidate_id: (
                        row.active_status,
                        row.is_rejected,
                        row.available_for_work,
                        row.profile_completeness,
                    )
                    for row in result.all()
                }
                changed_rows = [
                    {
                        "candidate_id": row["candidate_id"],
                        "active_status": to_bool(row["active_status"]),
                        "is_rejected": to_bool(row.get("is_rejected")),
                        "available_for_work": (
                            to_bool(row["available_for_work"])
                            if row.get("available_for_work") is not None else None
                        ),
                        "profile_completeness": row.get("profile_completeness"),
                    }
                    for row in batch
                    if row["candidate_id"] in current_statuses
                    and current_statuses[row["candidate_id"]]
                    != (
                        to_bool(row["active_status"]),
                        to_bool(row.get("is_rejected")),
                        (
                            to_bool(row["available_for_work"])
                            if row.get("available_for_work") is not None else None
                        ),
                        row.get("profile_completeness"),
                    )
                ]

                if not changed_rows:
                    continue

                changed_ids = [row["candidate_id"] for row in changed_rows]
                score_jobs = await self.db.execute(
                    select(CandidateJobScore.job_id).where(
                        CandidateJobScore.candidate_id.in_(changed_ids)
                    ).distinct()
                )
                affected_job_ids.update(row[0] for row in score_jobs.all())

                await self.db.execute(
                    text("""
                        UPDATE candidate_raw
                        SET active_status = :active_status,
                            is_rejected = :is_rejected,
                            available_for_work = :available_for_work,
                            profile_completeness = :profile_completeness
                        WHERE candidate_id = :candidate_id
                    """),
                    changed_rows,
                )

            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("[candidate status sync] failed to reconcile active statuses")
            raise

        return sorted(affected_job_ids)
