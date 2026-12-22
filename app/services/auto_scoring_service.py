import asyncio
import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.config.logging import logger
from app.core.execution_lock import ExecutionLockBusy, run_with_execution_lock
from app.core.scoring_concurrency import scoring_job_semaphore
from app.database.postgres import PostgresSessionLocal
from app.observability.metrics import record_scoring_job
from app.services.rule_scoring_service import RuleScoringService
from app.services.semantic_scoring_service import SemanticScoringService
from app.services.final_scoring_service import FinalScoringService
from app.services.candidate_eligibility import (
    candidate_eligibility_sql,
    candidate_resume_ready_sql,
)
from app.core.token_budget import has_sufficient_budget, get_remaining_budget


class AutoScoringService:
    def __init__(self, db: AsyncSession, session_factory=PostgresSessionLocal):
        self.db = db
        self.session_factory = session_factory
        self.rule_service = RuleScoringService(db)
        self.semantic_service = SemanticScoringService(db)
        self.final_service = FinalScoringService(db)

    async def find_jobs_needing_scoring(self, limit: int) -> list[int]:
        # Filter to ready jobs and ready candidates first, then count per job.
        # Replaces the jobs_raw x resume_processed CROSS JOIN over all jobs.
        query = text(f"""
            WITH ready_jobs AS (
                SELECT jr.job_id
                FROM jobs_raw jr
                JOIN job_processed jp ON jp.job_id = jr.job_id
                WHERE jr.jd_processed = true
                  AND jp.parse_status = 'STRUCTURED'
                  AND jp.structured_json IS NOT NULL
                  AND jr.job_status IS TRUE
                  AND jr.jobs_posted_status = 'POSTED'
            ),
            ready_candidates AS (
                SELECT cr.candidate_id
                FROM candidate_raw cr
                JOIN resume_processed rp ON rp.candidate_id = cr.candidate_id
                WHERE rp.structured_json IS NOT NULL
                  AND {candidate_eligibility_sql('cr')}
                  AND {candidate_resume_ready_sql('cr', 'rp')}
            ),
            unscored AS (
                SELECT cjs.job_id, COUNT(*) AS remaining
                FROM candidate_job_scores cjs
                JOIN ready_candidates rc ON rc.candidate_id = cjs.candidate_id
                WHERE cjs.job_id IN (SELECT job_id FROM ready_jobs)
                  AND cjs.overall_score IS NULL
                GROUP BY cjs.job_id
            ),
            has_row AS (
                SELECT cjs.job_id, COUNT(DISTINCT cjs.candidate_id) AS scored_pairs
                FROM candidate_job_scores cjs
                JOIN ready_candidates rc ON rc.candidate_id = cjs.candidate_id
                WHERE cjs.job_id IN (SELECT job_id FROM ready_jobs)
                GROUP BY cjs.job_id
            ),
            totals AS (
                SELECT rj.job_id,
                       COALESCE(u.remaining, 0)
                       + ((SELECT COUNT(*) FROM ready_candidates)
                          - COALESCE(h.scored_pairs, 0)) AS total_remaining
                FROM ready_jobs rj
                LEFT JOIN unscored u ON u.job_id = rj.job_id
                LEFT JOIN has_row h ON h.job_id = rj.job_id
            )
            SELECT job_id, total_remaining
            FROM totals
            WHERE total_remaining > 0
            ORDER BY total_remaining ASC, job_id ASC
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
        await self.db.rollback()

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

        async def score_job(job_id: int) -> dict:
            async with scoring_job_semaphore():
                started_at = time.perf_counter()
                outcome = "error"
                try:
                    result = await run_with_execution_lock(
                        lambda: self._execute_job(job_id),
                        lock_name=f"scoring_job_{job_id}",
                    )
                    outcome = result.get("status", "completed")
                    return result
                except ExecutionLockBusy:
                    outcome = "busy"
                    return {"job_id": job_id, "status": "busy"}
                finally:
                    record_scoring_job(outcome, time.perf_counter() - started_at)

        outcomes = await asyncio.gather(
            *(score_job(job_id) for job_id in job_ids),
            return_exceptions=True,
        )

        details = []
        completed_job_ids = []
        failed_job_ids = []
        skipped_job_ids = []
        for job_id, outcome in zip(job_ids, outcomes):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, Exception):
                logger.error(
                    f"[auto-score] job={job_id} scoring cycle failed: {outcome}"
                )
                failed_job_ids.append(job_id)
                details.append({
                    "job_id": job_id,
                    "status": "failed",
                    "error": str(outcome),
                })
                continue
            details.append(outcome)
            if outcome["status"] in ("completed", "partial"):
                if outcome["status"] == "partial":
                    failed_job_ids.append(job_id)
                else:
                    completed_job_ids.append(job_id)
            elif outcome["status"] == "job_not_eligible":
                skipped_job_ids.append(job_id)
            else:
                failed_job_ids.append(job_id)

        return {
            "jobs_processed": len(completed_job_ids),
            "jobs_attempted": len(job_ids),
            "failed_job_ids": failed_job_ids,
            "skipped_job_ids": skipped_job_ids,
            "details": details,
            "status": "partial" if failed_job_ids else "completed",
        }

    async def _execute_job(self, job_id: int) -> dict:
        async with self.session_factory() as db:
            service = AutoScoringService(db, session_factory=self.session_factory)
            return await service._score_job(job_id)

    async def _score_job(self, job_id: int) -> dict:
        try:
            rule_result = await self.rule_service.score_job_against_all_candidates(job_id)
            if rule_result.get("status") != "completed":
                return {
                    "job_id": job_id,
                    "status": rule_result.get("status"),
                    "rule": rule_result,
                }

            semantic_result = await self.semantic_service.generate_semantic_scores_for_job(job_id)
            if semantic_result.get("status") in ("job_not_ready", "job_not_eligible"):
                return {
                    "job_id": job_id,
                    "status": semantic_result.get("status"),
                    "rule": rule_result,
                    "semantic": semantic_result,
                }

            final_result = await self.final_service.finalize_scores_for_job(job_id)
            if final_result.get("status") == "job_not_eligible":
                return {
                    "job_id": job_id,
                    "status": "job_not_eligible",
                    "rule": rule_result,
                    "semantic": semantic_result,
                    "final": final_result,
                }

            is_partial = (
                bool(rule_result.get("skipped", 0))
                or semantic_result.get("status") != "completed"
                or final_result.get("status") != "completed"
            )
            status = "partial" if is_partial else "completed"
            if is_partial:
                logger.warning(
                    f"[auto-score] job={job_id} scoring cycle partially completed"
                )
            else:
                logger.info(f"[auto-score] job={job_id} scoring cycle complete")
            return {
                "job_id": job_id,
                "status": status,
                "rule": rule_result,
                "semantic": semantic_result,
                "final": final_result,
            }
        except Exception as error:
            logger.error(f"[auto-score] job={job_id} scoring cycle failed: {error}")
            raise
