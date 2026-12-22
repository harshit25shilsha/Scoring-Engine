import asyncio
import json
from datetime import datetime, timezone
from typing import Optional, Dict, Any

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.config.logging import logger
from app.database.models import (
    CandidateJobScore,
    CandidateRaw,
    JobRaw,
    ResumeProcessed,
    JobProcessed,
)
from app.llm.semantic_matcher import SemanticMatcher
from app.parsers.skill_parser import as_skill_list, extract_known_skills, merge_skills

from app.scoring.review_guard import reconcile_review_with_skill_facts
from app.scoring.similarity import blend_fallback_score
from app.services.job_eligibility import is_job_posted
from app.services.candidate_eligibility import (
    candidate_eligibility_conditions,
    candidate_resume_ready_conditions,
    is_candidate_resume_ready,
    is_candidate_eligible,
)

class SemanticScoringService:
    def __init__(self, db: AsyncSession, matcher: Optional[SemanticMatcher] = None):
        """Create service.

        Args:
            db: async SQLAlchemy session
            matcher: optional injectable `SemanticMatcher` for easier testing
        """
        self.db = db
        self.matcher = matcher or SemanticMatcher()

    async def _compare(self, candidate_structured: Dict[str, Any], job_structured: Dict[str, Any]) -> Dict[str, Any]:
        """Run matcher.compare in a thread to avoid blocking the event loop."""
        return await asyncio.to_thread(self.matcher.compare, candidate_structured, job_structured) or {}

    async def _inputs_unchanged(
        self,
        job_id: int,
        candidate_id: int,
        job_version: tuple,
        candidate_version: tuple,
    ) -> bool:
        job_result = await self.db.execute(
            select(
                JobRaw.last_synced_at,
                JobProcessed.processed_at,
                JobProcessed.jd_hash,
            )
            .join(JobProcessed, JobProcessed.job_id == JobRaw.job_id)
            .where(JobRaw.job_id == job_id)
            .with_for_update(read=True)
        )
        current_job = job_result.one_or_none()
        if current_job is None or tuple(current_job) != job_version:
            return False

        candidate_result = await self.db.execute(
            select(
                CandidateRaw.last_synced_at,
                ResumeProcessed.processed_at,
                ResumeProcessed.resume_hash,
            )
            .join(
                ResumeProcessed,
                ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
            )
            .where(CandidateRaw.candidate_id == candidate_id)
            .with_for_update(read=True)
        )
        current_candidate = candidate_result.one_or_none()
        return (
            current_candidate is not None
            and tuple(current_candidate) == candidate_version
        )

    async def generate_semantic_scores_for_job(self, job_id: int) -> dict:
        job_raw = await self.db.get(JobRaw, job_id)
        if job_raw is None:
            return {"job_id": job_id, "status": "job_not_ready"}
        if not await is_job_posted(self.db, job_id):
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

        job_version = (
            job_raw.last_synced_at,
            job_processed.processed_at,
            job_processed.jd_hash,
        )
        job_structured = json.loads(job_processed.structured_json)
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
                CandidateJobScore.semantic_score.is_(None),
                *candidate_resume_ready_conditions(),
                *candidate_eligibility_conditions(),
            )
        )
        pending_scores = result.scalars().all()

        if not pending_scores:
            return {"job_id": job_id, "status": "completed", "llm_reviewed": 0, "fallback_scored": 0}

        def ranking_key(score_row):
            rule = score_row.rule_score or 0
            sim = score_row.embedding_similarity or 0
            return (rule + sim) / 2

        ranked = sorted(pending_scores, key=ranking_key, reverse=True)

        eligible_for_llm = [
            s for s in ranked
            if (s.rule_score or 0) >= settings.SEMANTIC_REVIEW_MIN_RULE_SCORE
        ][: settings.SEMANTIC_REVIEW_TOP_N_PER_JOB]

        eligible_score_rows = [
            (score.id, score.candidate_id) for score in eligible_for_llm
        ]
        eligible_ids = {score_id for score_id, _ in eligible_score_rows}
        fallback_score_ids = {s.id for s in ranked if s.id not in eligible_ids}
        score_inputs = {
            score.id: (
                score.candidate_id,
                score.rule_score,
                score.embedding_similarity,
            )
            for score in pending_scores
        }
        candidate_ids_for_versions = sorted(
            {score.candidate_id for score in pending_scores}
        )
        candidate_versions_result = await self.db.execute(
            select(
                CandidateRaw.candidate_id,
                CandidateRaw.last_synced_at,
                ResumeProcessed.processed_at,
                ResumeProcessed.resume_hash,
            )
            .join(
                ResumeProcessed,
                ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
            )
            .where(CandidateRaw.candidate_id.in_(candidate_ids_for_versions))
        )
        candidate_versions = {
            row.candidate_id: tuple(row[1:])
            for row in candidate_versions_result.all()
        }

        logger.info(
            f"[semantic-score] job={job_id} total_pending={len(pending_scores)} "
            f"llm_review={len(eligible_for_llm)} fallback={len(fallback_score_ids)}"
        )

        llm_reviewed, llm_failed = 0, 0
        failed_llm_score_ids: set[int] = set()

        candidate_ids = [
            candidate_id for _, candidate_id in eligible_score_rows
        ]
        resumes_map = {}
        if candidate_ids:
            res_result = await self.db.execute(
                select(ResumeProcessed)
                .join(
                    CandidateRaw,
                    CandidateRaw.candidate_id == ResumeProcessed.candidate_id,
                )
                .where(
                    ResumeProcessed.candidate_id.in_(candidate_ids),
                    *candidate_resume_ready_conditions(),
                    *candidate_eligibility_conditions(),
                )
            )
            fetched_resumes = res_result.scalars().all()
            resumes_map = {
                resume.candidate_id: {
                    "structured_json": resume.structured_json,
                    "cleaned_text": resume.cleaned_text,
                    "resume_text": resume.resume_text,
                }
                for resume in fetched_resumes
            }

        # Claim and process each eligible candidate one-at-a-time using FOR UPDATE SKIP LOCKED
        # This prevents duplicate work across concurrent workers by letting the DB lock the row.
        for score_id, candidate_id in eligible_score_rows:
            claimed = None
            try:
                # Try to atomically claim this candidate row. If another worker has locked it,
                # skip it (SKIP LOCKED). Use existing transaction if present to avoid nested begins.
                claim_q = (
                    select(CandidateJobScore)
                    .where(
                        CandidateJobScore.id == score_id,
                        CandidateJobScore.semantic_score.is_(None),
                    )
                    .with_for_update(skip_locked=True)
                )

                claim_res = await self.db.execute(claim_q)
                claimed = claim_res.scalar_one_or_none()
                if claimed is None:
                    continue

                resume = resumes_map.get(claimed.candidate_id)
                if resume is None or not resume["structured_json"]:
                    llm_failed += 1
                    failed_llm_score_ids.add(claimed.id)
                    logger.warning(
                        f"[semantic-score] missing or empty resume for candidate={claimed.candidate_id} job={job_id}"
                    )
                    await self.db.rollback()
                    continue
                if not await is_candidate_eligible(self.db, claimed.candidate_id):
                    await self.db.rollback()
                    continue
                if not await is_candidate_resume_ready(self.db, claimed.candidate_id):
                    await self.db.rollback()
                    continue

                try:
                    candidate_structured = json.loads(resume["structured_json"])
                except json.JSONDecodeError:
                    llm_failed += 1
                    failed_llm_score_ids.add(claimed.id)
                    logger.exception(
                        f"[semantic-score] invalid resume JSON for candidate={claimed.candidate_id} job={job_id}"
                    )
                    await self.db.rollback()
                    continue

                # The rule scorer's persisted facts include lexical/semantic matches and
                # the source span used to support each one.
                resume_text = (
                    resume["cleaned_text"] or resume["resume_text"] or ""
                )
                score_evidence = json.loads(claimed.evidence or "{}")
                skill_facts = score_evidence.get("skills", {})
                present_skills = merge_skills(
                    skill_facts.get("matched", []),
                    skill_facts.get("matched_preferred", []),
                )
                absent_skills = merge_skills(
                    skill_facts.get("missing", []),
                    skill_facts.get("missing_preferred", []),
                )
                candidate_structured["skills"] = merge_skills(
                    as_skill_list(candidate_structured.get("skills")),
                    extract_known_skills(resume_text),
                )
                candidate_structured["resume_text"] = resume_text
                candidate_structured["verified_job_skill_presence"] = {
                    "present_in_resume": present_skills,
                    "not_found_in_resume": absent_skills,
                    "evidence_spans": skill_facts.get("evidence_spans", {}),
                    "semantic_matches": skill_facts.get("semantic_matches", {}),
                    "search_evidence": skill_facts.get("search_evidence", {}),
                }
                candidate_structured["profile"] = score_evidence.get("profile")
                candidate_structured["role_relevance"] = score_evidence.get("role")
                candidate_structured["project_experience"] = score_evidence.get("project")
                candidate_structured["profile_alignment"] = score_evidence.get(
                    "profile_alignment"
                )
                candidate_structured["employment_history"] = score_evidence.get("employment")

                try:
                    semantic_result = await self._compare(candidate_structured, job_structured)

                    strengths, weaknesses = reconcile_review_with_skill_facts(
                        semantic_result.get("strengths"),
                        semantic_result.get("weaknesses"),
                        present_skills,
                        absent_skills,
                        semantic_result.get("skill_claims"),
                    )

                    if not await self._inputs_unchanged(
                        job_id,
                        claimed.candidate_id,
                        job_version,
                        candidate_versions.get(claimed.candidate_id, ()),
                    ):
                        await self.db.rollback()
                        logger.warning(
                            f"[semantic-score] dropping stale result for "
                            f"candidate={claimed.candidate_id} job={job_id}"
                        )
                        continue

                    claimed.semantic_score = float(semantic_result.get("semantic_score", 0))
                    claimed.strengths = json.dumps(strengths)
                    claimed.weaknesses = json.dumps(weaknesses)
                    claimed.recommendation = semantic_result.get("recommendation")
                    claimed.llm_reviewed = True
                    claimed.score_source = "llm_reviewed"

                    existing_missing = json.loads(claimed.missing_skills or "[]")
                    seen_lower = set()
                    deduped_missing = []
                    for skill in existing_missing:
                        key = skill.strip().lower()
                        if key not in seen_lower:
                            seen_lower.add(key)
                            deduped_missing.append(skill)
                    claimed.missing_skills = json.dumps(deduped_missing)

                    claimed.generated_at = datetime.now(timezone.utc)

                    if not await is_candidate_eligible(self.db, claimed.candidate_id):
                        await self.db.rollback()
                        continue

                    await self.db.commit()
                    llm_reviewed += 1
                    logger.info(
                        f"[semantic-score] candidate={claimed.candidate_id} job={job_id} "
                        f"LLM-reviewed semantic_score={claimed.semantic_score}"
                    )
                except Exception as e:
                    if isinstance(e, SQLAlchemyError):
                        await self.db.rollback()
                        raise
                    llm_failed += 1
                    failed_llm_score_ids.add(claimed.id)
                    await self.db.rollback()
                    logger.exception(
                        f"[semantic-score] candidate={claimed.candidate_id} job={job_id} failed: {e}"
                    )

            except SQLAlchemyError:
                await self.db.rollback()
                raise
            except Exception:
                if claimed is not None:
                    failed_llm_score_ids.add(claimed.id)
                    llm_failed += 1
                    await self.db.rollback()
                logger.exception(
                    f"[semantic-score] unexpected error claiming/processing candidate={candidate_id} job={job_id}"
                )

            await asyncio.sleep(settings.GROQ_BATCH_DELAY_SECONDS)

        # Candidates whose detailed LLM review fails still receive the existing
        # embedding fallback so a provider error cannot leave ready pairs incomplete.
        fallback_score_ids.update(failed_llm_score_ids)
        fallback_scored = 0
        if fallback_score_ids:
            fallback_result = await self.db.execute(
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
                    CandidateJobScore.id.in_(fallback_score_ids),
                    CandidateJobScore.job_id == job_id,
                    CandidateJobScore.rule_score.is_not(None),
                    CandidateJobScore.semantic_score.is_(None),
                    *candidate_resume_ready_conditions(),
                    *candidate_eligibility_conditions(),
                )
                .with_for_update(of=CandidateJobScore, skip_locked=True)
            )
            fallback_rows = fallback_result.scalars().all()
            for score_row in fallback_rows:
                candidate_id = score_row.candidate_id
                if not await self._inputs_unchanged(
                    job_id,
                    candidate_id,
                    job_version,
                    candidate_versions.get(candidate_id, ()),
                ):
                    logger.warning(
                        f"[semantic-score] dropping stale fallback for "
                        f"candidate={candidate_id} job={job_id}"
                    )
                    continue
                _, rule_score, embedding_similarity = score_inputs[score_row.id]
                score_row.semantic_score = blend_fallback_score(
                    embedding_similarity,
                    rule_score,
                )
                score_row.recommendation = (
                    "Not selected for detailed AI review this cycle (outside top-ranked "
                    "candidates by rule + embedding similarity). Score blends resume-to-job "
                    "semantic similarity with rule-based match, not a full LLM assessment."
                )
                score_row.llm_reviewed = False
                score_row.generated_at = datetime.now(timezone.utc)
                score_row.score_source = "embedding_fallback"
                fallback_scored += 1
            if fallback_rows:
                await self.db.commit()

        remaining_result = await self.db.execute(
            select(func.count())
            .select_from(CandidateJobScore)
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
                CandidateJobScore.semantic_score.is_(None),
                *candidate_resume_ready_conditions(),
                *candidate_eligibility_conditions(),
            )
        )
        remaining = remaining_result.scalar_one()
        summary = {
            "job_id": job_id,
            "status": "partial" if remaining else "completed",
            "llm_reviewed": llm_reviewed,
            "llm_failed": llm_failed,
            "fallback_scored": fallback_scored,
            "remaining": remaining,
        }
        logger.info(f"[semantic-score] job={job_id} cycle complete — {summary}")
        return summary
