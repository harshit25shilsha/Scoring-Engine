import json
import time
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.config.logging import logger
from app.database.models import CandidateJobScore, CandidateRaw, JobRaw
from app.database.models import JobProcessed, ResumeProcessed
from app.services.job_eligibility import is_job_posted
from app.services.candidate_eligibility import (
    candidate_eligibility_conditions,
    candidate_resume_ready_conditions,
)
from app.core.cache import get_cached_ranked_candidates, set_cached_ranked_candidates, invalidate_ranked_candidates_cache
from app.observability.metrics import record_ranking_query
from app.scoring.role_relevance import role_overall_cap, role_recommendation

class FinalScoringService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def _refresh_job_posting_status(self, job_raw: JobRaw) -> bool:
        return await is_job_posted(self.db, job_raw.job_id)

    @staticmethod
    def _empty_ranked_candidates(
        job_id: int, page: int, page_size: int, status: str
    ) -> dict:
        return {
            "job_id": job_id,
            "status": status,
            "total_candidates": 0,
            "page": page,
            "page_size": page_size,
            "total_pages": 0,
            "results": [],
        }

    async def finalize_scores_for_job(self, job_id: int) -> dict:
        job_raw = await self.db.get(JobRaw, job_id)
        if job_raw is None:
            return {"job_id": job_id, "status": "job_not_ready"}
        if not await self._refresh_job_posting_status(job_raw):
            return {"job_id": job_id, "status": "job_not_eligible"}

        if not job_raw.jd_processed:
            return {"job_id": job_id, "status": "job_not_ready"}
        job_processed = await self.db.get(JobProcessed, job_id)
        if (
            job_processed is None
            or job_processed.parse_status != "STRUCTURED"
            or not job_processed.structured_json
        ):
            return {"job_id": job_id, "status": "job_not_ready"}

        result = await self.db.execute(
            select(CandidateJobScore)
            .join(
                CandidateRaw,
                CandidateRaw.candidate_id == CandidateJobScore.candidate_id,
            )
            .join(
                ResumeProcessed,
                ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
            )
            .where(
                CandidateJobScore.job_id == job_id,
                CandidateJobScore.rule_score.is_not(None),
                CandidateJobScore.semantic_score.is_not(None),
                CandidateJobScore.overall_score.is_(None),
                *candidate_resume_ready_conditions(),
                *candidate_eligibility_conditions(),
            )
            .with_for_update(of=CandidateJobScore, skip_locked=True)
        )
        scores = result.scalars().all()

        updated = 0
        for score_row in scores:
            overall = (
                score_row.rule_score * settings.RULE_SCORE_WEIGHT
                + score_row.semantic_score * settings.SEMANTIC_SCORE_WEIGHT
            )
            overall = min(
                overall,
                role_overall_cap(getattr(score_row, "evidence", None)),
            )
            score_row.overall_score = round(overall, 2)

            note = role_recommendation(
                getattr(score_row, "evidence", None), score_row.overall_score
            )
            if note:
                score_row.recommendation = note

            if score_row.override_score is not None:
                score_row.score_source = "manual_override"
            score_row.generated_at = datetime.now(timezone.utc)
            updated += 1

        if not await self._refresh_job_posting_status(job_raw):
            await self.db.rollback()
            await invalidate_ranked_candidates_cache(job_id)
            return {"job_id": job_id, "status": "job_not_eligible"}
        if not job_raw.jd_processed:
            await self.db.rollback()
            return {"job_id": job_id, "status": "job_not_ready"}

        await self.db.commit()
        logger.info(f"[final-score] job={job_id} finalized={updated}")
        await invalidate_ranked_candidates_cache(job_id)

        return {"job_id": job_id, "status": "completed", "finalized": updated}

    async def override_candidate_score(
        self, candidate_id: int, job_id: int, override_score: float, note: str, overridden_by: str
    ) -> dict:
        result = await self.db.execute(
            select(CandidateJobScore).where(
                CandidateJobScore.candidate_id == candidate_id,
                CandidateJobScore.job_id == job_id,
            )
        )
        score_row = result.scalar_one_or_none()

        if score_row is None:
            return {"status": "not_found", "candidate_id": candidate_id, "job_id": job_id}

        score_row.override_score = override_score
        score_row.override_note = note
        score_row.overridden_by = overridden_by
        score_row.score_source = "manual_override"
        score_row.overridden_at = datetime.now(timezone.utc)
        await self.db.commit()

        logger.info(
            f"[override] candidate={candidate_id} job={job_id} "
            f"override_score={override_score} by={overridden_by}"
        )

        await invalidate_ranked_candidates_cache(job_id)

        return {
            "status": "completed",
            "candidate_id": candidate_id,
            "job_id": job_id,
            "override_score": override_score,
            "effective_score": override_score,
            "override_note": note,
            "overridden_by": overridden_by,
            "score_source":"manual_override",
        }

    async def get_ranked_candidates(
        self,
        job_id: int,
        page: int = 1,
        page_size: int = 20,
        min_score: float | None = None,
        sort_by: str = "overall_score",
        sort_order: str = "desc",
    ) -> dict:
        job_raw = await self.db.get(JobRaw, job_id)
        if job_raw is None:
            return self._empty_ranked_candidates(job_id, page, page_size, "job_not_found")
        if not await self._refresh_job_posting_status(job_raw):
            await invalidate_ranked_candidates_cache(job_id)
            return self._empty_ranked_candidates(job_id, page, page_size, "job_not_eligible")
        if not job_raw.jd_processed:
            await invalidate_ranked_candidates_cache(job_id)
            return self._empty_ranked_candidates(job_id, page, page_size, "job_not_ready")
        job_processed = await self.db.get(JobProcessed, job_id)
        if (
            job_processed is None
            or job_processed.parse_status != "STRUCTURED"
            or not job_processed.structured_json
        ):
            await invalidate_ranked_candidates_cache(job_id)
            return self._empty_ranked_candidates(job_id, page, page_size, "job_not_ready")

        cached = await get_cached_ranked_candidates(job_id, page, page_size, min_score, sort_by, sort_order)
        if cached is not None:
            if not await self._refresh_job_posting_status(job_raw):
                await invalidate_ranked_candidates_cache(job_id)
                return self._empty_ranked_candidates(
                    job_id, page, page_size, "job_not_eligible"
                )
            logger.info(f"[cache] hit for job={job_id} page={page}")
            return cached

        effective_score = func.coalesce(
            CandidateJobScore.override_score,
            CandidateJobScore.overall_score,
        )
        ranking_filters = [
            CandidateJobScore.job_id == job_id,
            CandidateJobScore.overall_score.is_not(None),
            *candidate_resume_ready_conditions(),
            *candidate_eligibility_conditions(),
        ]
        from_tables = (
            select(CandidateJobScore)
            .join(
                CandidateRaw,
                CandidateRaw.candidate_id == CandidateJobScore.candidate_id,
            )
            .join(
                ResumeProcessed,
                ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
            )
        )

        if min_score is not None:
            ranking_filters.append(effective_score >= min_score)

        query = from_tables.where(*ranking_filters)

        sort_column_map = {
            "overall_score": effective_score,
            "rule_score": CandidateJobScore.rule_score,
            "semantic_score": CandidateJobScore.semantic_score,
            "experience_score": CandidateJobScore.experience_score,
        }
        sort_column = sort_column_map.get(sort_by, effective_score)
        offset = (page - 1) * page_size
        count_query = select(func.count()).select_from(
            query.with_only_columns(CandidateJobScore.id)
            .order_by(None)
            .subquery()
        )
        query_started = time.perf_counter() 
        total = (await self.db.execute(count_query)).scalar_one()
        page_query = (
            query.order_by(
                sort_column.desc() if sort_order == "desc" else sort_column.asc(),
                CandidateJobScore.candidate_id.asc(),
                CandidateJobScore.id.asc(),
            )
            .offset(offset)
            .limit(page_size)
        )

        page_result = await self.db.execute(page_query)
        paginated = page_result.scalars().all()
        record_ranking_query(time.perf_counter() - query_started)

        results = [
            {
                "candidate_id": s.candidate_id,
                "overall_score": s.overall_score,
                "effective_score": (
                    s.override_score
                    if s.override_score is not None
                    else s.overall_score
                ),
                "rule_score": s.rule_score,
                "semantic_score": s.semantic_score,
                "skills_score": s.skills_score,
                "experience_score": s.experience_score,
                "education_score": s.education_score,
                "location_score": s.location_score,
                "override_score": s.override_score,
                "override_note": s.override_note,
                "overridden_by": s.overridden_by,
                "score_source": s.score_source,
                "matched_skills": json.loads(s.matched_skills or "[]"),
                "missing_skills": json.loads(s.missing_skills or "[]"),
                "evidence": json.loads(s.evidence or "{}"),
                "strengths": json.loads(s.strengths or "[]"),
                "weaknesses": json.loads(s.weaknesses or "[]"),
                "recommendation": s.recommendation,
            }
            for s in paginated
        ]

        response = {
            "job_id": job_id,
            "total_candidates": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
            "results": results,
        }

        if not await self._refresh_job_posting_status(job_raw):
            await invalidate_ranked_candidates_cache(job_id)
            return self._empty_ranked_candidates(job_id, page, page_size, "job_not_eligible")

        await set_cached_ranked_candidates(job_id, page, page_size, min_score, sort_by, sort_order, response)
        return response
