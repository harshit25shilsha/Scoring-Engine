from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.config import settings
from app.config.logging import logger
from app.database.models import JobRaw, ResumeProcessed, CandidateJobScore
from app.services.rule_scoring_service import RuleScoringService
from app.services.semantic_scoring_service import SemanticScoringService
from app.services.final_scoring_service import FinalScoringService
from app.core.token_budget import has_sufficient_budget, get_remaining_budget


class AutoScoringService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.rule_service = RuleScoringService(db)
        self.semantic_service = SemanticScoringService(db)
        self.final_service = FinalScoringService(db)

    async def find_jobs_needing_scoring(self, limit: int) -> list[int]:
        query = text("""
            SELECT jr.job_id,
                   COALESCE(unscored.remaining, 0) + COALESCE(never_scored.missing, 0) AS total_remaining
            FROM jobs_raw jr
            LEFT JOIN (
                SELECT job_id, COUNT(*) AS remaining
                FROM candidate_job_scores
                JOIN candidate_raw cr ON cr.candidate_id = candidate_job_scores.candidate_id
                WHERE overall_score IS NULL
                  AND cr.active_status = true
                  AND cr.is_rejected IS NOT TRUE
                GROUP BY job_id
            ) unscored ON unscored.job_id = jr.job_id
            LEFT JOIN (
                SELECT jr2.job_id, COUNT(rp.candidate_id) AS missing
                FROM jobs_raw jr2
                CROSS JOIN resume_processed rp
                JOIN candidate_raw cr ON cr.candidate_id = rp.candidate_id
                WHERE rp.structured_json IS NOT NULL
                  AND cr.active_status = true
                  AND cr.is_rejected IS NOT TRUE
                  AND NOT EXISTS (
                      SELECT 1 FROM candidate_job_scores cjs
                      WHERE cjs.job_id = jr2.job_id AND cjs.candidate_id = rp.candidate_id
                  )
                GROUP BY jr2.job_id
            ) never_scored ON never_scored.job_id = jr.job_id
            WHERE jr.jd_processed = true
              AND jr.jobs_posted_status = 'POSTED'
              AND (COALESCE(unscored.remaining, 0) + COALESCE(never_scored.missing, 0)) > 0
            ORDER BY total_remaining ASC
            LIMIT :limit
        """)
        result = await self.db.execute(query, {"limit": limit})
        return [row[0] for row in result.all()]

    async def run_scoring_cycle(self) -> dict:
        if not has_sufficient_budget():
            remaining = get_remaining_budget()
            logger.warning(
                f"[auto-score] skipping cycle — insufficient Groq token budget "
                f"remaining today ({remaining} tokens)"
            )
            return {
                "jobs_processed": 0,
                "jobs_attempted": 0,
                "failed_job_ids": [],
                "details": [],
                "status": "skipped_budget_exhausted",
            }

        job_ids = await self.find_jobs_needing_scoring(settings.MAX_JOBS_PER_SCORING_CYCLE)

        if not job_ids:
            logger.info("[auto-score] no jobs pending scoring this cycle")
            return {
                "jobs_processed": 0,
                "jobs_attempted": 0,
                "failed_job_ids": [],
                "details": [],
                "status": "completed",
            }

        logger.info(f"[auto-score] cycle processing jobs (fewest remaining first): {job_ids}")

        details = []
        completed_job_ids = []
        failed_job_ids = []
        skipped_job_ids = []
        for job_id in job_ids:
            try:
                rule_result = await self.rule_service.score_job_against_all_candidates(job_id)
                if rule_result.get("status") != "completed":
                    outcome = {
                        "job_id": job_id,
                        "status": rule_result.get("status"),
                        "rule": rule_result,
                    }
                    details.append(outcome)
                    if rule_result.get("status") == "job_not_eligible":
                        skipped_job_ids.append(job_id)
                    else:
                        failed_job_ids.append(job_id)
                    continue

                semantic_result = await self.semantic_service.generate_semantic_scores_for_job(job_id)
                if semantic_result.get("status") != "completed":
                    outcome = {
                        "job_id": job_id,
                        "status": semantic_result.get("status"),
                        "rule": rule_result,
                        "semantic": semantic_result,
                    }
                    details.append(outcome)
                    if semantic_result.get("status") == "job_not_eligible":
                        skipped_job_ids.append(job_id)
                    else:
                        failed_job_ids.append(job_id)
                    continue

                final_result = await self.final_service.finalize_scores_for_job(job_id)
                if final_result.get("status") == "job_not_eligible":
                    details.append({
                        "job_id": job_id,
                        "status": "job_not_eligible",
                        "rule": rule_result,
                        "semantic": semantic_result,
                        "final": final_result,
                    })
                    skipped_job_ids.append(job_id)
                    continue

                is_partial = (
                    bool(rule_result.get("skipped", 0))
                    or bool(semantic_result.get("llm_failed", 0))
                    or final_result.get("status") != "completed"
                )
                outcome = {
                    "job_id": job_id,
                    "status": "partial" if is_partial else "completed",
                    "rule": rule_result,
                    "semantic": semantic_result,
                    "final": final_result,
                }
                details.append(outcome)
                if is_partial:
                    failed_job_ids.append(job_id)
                    logger.warning(
                        f"[auto-score] job={job_id} scoring cycle partially completed"
                    )
                else:
                    completed_job_ids.append(job_id)
                    logger.info(f"[auto-score] job={job_id} scoring cycle complete")

            except Exception as e:
                await self.db.rollback()
                logger.error(f"[auto-score] job={job_id} scoring cycle failed: {e}")
                failed_job_ids.append(job_id)
                details.append({
                    "job_id": job_id,
                    "status": "failed",
                    "error": str(e),
                })

        return {
            "jobs_processed": len(completed_job_ids),
            "jobs_attempted": len(job_ids),
            "failed_job_ids": failed_job_ids,
            "skipped_job_ids": skipped_job_ids,
            "details": details,
            "status": "partial" if failed_job_ids else "completed",
        }