from datetime import datetime, timezone
from typing import Sequence

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import invalidate_ranked_candidates_cache
from app.config.logging import logger
from app.database.models import CandidateJobScore, CandidateRaw
from app.repositories.postgres.score_invalidation import invalidate_candidate_scores
from app.utils.coercion import to_bool, to_int

CANDIDATE_STATUS_SYNC_BATCH_SIZE = 500


class CandidateRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def upsert_many(self, candidates: Sequence[dict]) -> int:
        if not candidates:
            return 0

        now = datetime.now(timezone.utc)
        rows = [
            {
                "candidate_id": c["candidate_id"],
                "first_name": c.get("first_name"),
                "last_name": c.get("last_name"),
                "email": c.get("email"),
                "current_designation": c.get("current_designation"),
                "currently_working_company_name": c.get("currently_working_company_name"),
                "key_experience": c.get("key_experience"),
                "key_experience_in_month": to_int(c.get("key_experience_in_month")),
                "overview": c.get("overview"),
                "resume_file_name": c.get("resume_file_name"),
                "resume_file_url": c.get("resume_file_url"),
                "city": c.get("city"),
                "state": c.get("state"),
                "country": c.get("country"),
                "active_status": to_bool(c.get("active_status")),
                "is_rejected": to_bool(c.get("is_rejected")),
                "available_for_work": (
                    to_bool(c["available_for_work"])
                    if c.get("available_for_work") is not None else None
                ),
                "profile_completeness": c.get("profile_completeness"),
                "candidate_type": c.get("candidate_type"),
                "vendor_id": c.get("vendor_id"),
                "sync_status": "SYNCED",
                "resume_processed": False,
                "last_synced_at": now,
            }
            for c in candidates
        ]

        candidate_ids = [row["candidate_id"] for row in rows]
        affected_job_ids = await invalidate_candidate_scores(self.db, candidate_ids)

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
        await self.db.commit()
        for job_id in affected_job_ids:
            await invalidate_ranked_candidates_cache(job_id)
        return len(rows)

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
