import json
import math
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.config.logging import logger
from app.database.models import (
    CandidateRaw, JobRaw, ResumeProcessed, JobProcessed, CandidateJobScore,
)
from app.embeddings.embedding_service import EmbeddingService
from app.parsers.skill_parser import (
    as_skill_list,
    extract_known_skills,
    find_skill_evidence,
    merge_skills,
    normalize_skill,
    split_text_spans,
)
from app.scoring.rule_engine import (
    classify_experience,
    combine_weighted_scores,
    detect_open_ended_experience,
    evaluate_location,
    experience_is_verified,
    derive_experience_years,
    has_location_requirement,
    score_education,
    score_experience,
    score_skills,
)
from app.scoring.similarity import similarity_to_percentage
from app.services.job_eligibility import is_job_posted
from app.services.candidate_eligibility import is_candidate_eligible
from app.core.cache import invalidate_ranked_candidates_cache


class RuleScoringService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def score_job_against_all_candidates(self, job_id: int) -> dict:
        job_raw = await self.db.get(JobRaw, job_id)
        if job_raw is None:
            return {"job_id": job_id, "status": "job_not_ready"}
        if not await is_job_posted(self.db, job_id):
            return {"job_id": job_id, "status": "job_not_eligible"}

        job_processed = await self.db.get(JobProcessed, job_id)

        if job_processed is None or not job_processed.structured_json:
            return {"job_id": job_id, "status": "job_not_ready"}

        job_structured = json.loads(job_processed.structured_json)

        result = await self.db.execute(
            select(ResumeProcessed)
            .join(
                CandidateRaw,
                CandidateRaw.candidate_id == ResumeProcessed.candidate_id,
            )
            .where(
                ResumeProcessed.structured_json.is_not(None),
                CandidateRaw.active_status.is_(True),
                CandidateRaw.is_rejected.is_not(True),
            )
        )
        resumes = result.scalars().all()

        candidate_ids = [r.candidate_id for r in resumes]
        candidates_result = await self.db.execute(
            select(CandidateRaw).where(
                CandidateRaw.candidate_id.in_(candidate_ids),
                CandidateRaw.active_status.is_(True),
                CandidateRaw.is_rejected.is_not(True),
            )
        )
        candidates_by_id = {c.candidate_id: c for c in candidates_result.scalars().all()}

        # Bulk, Postgres-native similarity for ALL candidates in one query,
        # instead of one Python cosine_similarity() call per candidate.
        similarities_by_candidate = await self._fetch_bulk_similarities(job_processed.embedding)

        scored, skipped = 0, 0

        for resume in resumes:
            candidate_id_for_log = resume.candidate_id
            candidate_raw = candidates_by_id.get(resume.candidate_id)

            if candidate_raw is None:
                skipped += 1
                continue

            try:
                raw_similarity = similarities_by_candidate.get(resume.candidate_id)
                embedding_sim_pct = (
                    similarity_to_percentage(raw_similarity) if raw_similarity is not None else None
                )

                pair_scored = await self._score_pair(
                    candidate_raw, resume, job_raw, job_processed, job_structured, embedding_sim_pct
                )
                if pair_scored:
                    scored += 1
                else:
                    skipped += 1
            except Exception as e:
                await self.db.rollback()
                logger.error(
                    f"[rule-score] candidate={candidate_id_for_log} job={job_id} failed: {e}"
                )
                skipped += 1

        logger.info(f"[rule-score] job={job_id} scored={scored} skipped={skipped}")
        await invalidate_ranked_candidates_cache(job_id)
        return {"job_id": job_id, "status": "completed", "scored": scored, "skipped": skipped}

    async def _fetch_bulk_similarities(self, job_embedding) -> dict[int, float]:
        """
        Single Postgres-native query computing cosine similarity between the job's
        embedding and EVERY candidate's embedding at once, using pgvector's <=> operator.
        Returns {candidate_id: similarity} for all structured, embedded candidates.
        """
        if job_embedding is None:
            return {}

        # pgvector over asyncpg expects the vector as a literal string like '[0.1,0.2,...]'
        job_embedding_str = "[" + ",".join(str(float(x)) for x in job_embedding) + "]"

        query = text("""
            SELECT rp.candidate_id,
                   1 - (rp.embedding <=> CAST(:job_embedding AS vector)) AS similarity
            FROM resume_processed rp
            JOIN candidate_raw cr ON cr.candidate_id = rp.candidate_id
            WHERE rp.structured_json IS NOT NULL
              AND rp.embedding IS NOT NULL
              AND cr.active_status = true
              AND cr.is_rejected IS NOT TRUE
        """)
        result = await self.db.execute(query, {"job_embedding": job_embedding_str})
        return {row[0]: row[1] for row in result.all()}

    async def _score_pair(
        self, candidate_raw, resume, job_raw, job_processed, job_structured, embedding_sim_pct
    ) -> bool:
        if not await is_candidate_eligible(self.db, candidate_raw.candidate_id):
            return False

        candidate_structured = json.loads(resume.structured_json)
        resume_text = resume.cleaned_text or resume.resume_text or ""

        # Stored structured skills can be stale (extracted before the deterministic
        # known-skill scan existed) or incomplete. Re-scan the full resume text now.
        candidate_skills = merge_skills(
            as_skill_list(candidate_structured.get("skills")),
            extract_known_skills(resume_text),
        )
        job_skills = merge_skills(
            job_structured.get("required_skills"),
            job_structured.get("preferred_skills"),
        )
        semantic_matches, text_evidence, search_evidence = self._semantic_skill_evidence(
            candidate_skills, job_skills, resume_text
        )

        skills_result = score_skills(
            candidate_skills=candidate_skills,
            required_skills=job_structured.get("required_skills", []),
            preferred_skills=job_structured.get("preferred_skills", []),
            extraction_uncertain=job_processed.skills_extraction_uncertain,
            candidate_text=resume_text,
            preferred_weight=settings.PREFERRED_SKILLS_WEIGHT,
            semantic_matches=semantic_matches,
            text_evidence=text_evidence,
        )

        candidate_years = derive_experience_years(
            candidate_structured.get("work_experience"),
            candidate_structured.get("total_experience_years"),
            resume_text,
            stated_is_lower_bound=bool(
                candidate_structured.get("total_experience_is_lower_bound")
            ),
        )
        min_years = job_structured.get("minimum_experience_years")
        max_years = job_structured.get("maximum_experience_years")
        experience_is_lower_bound = bool(
            candidate_structured.get("total_experience_is_lower_bound")
        ) or detect_open_ended_experience(resume_text, candidate_years)
        experience_verified = experience_is_verified(candidate_structured.get("work_experience"))

        exp_score = score_experience(
            candidate_years=candidate_years,
            min_years=min_years,
            max_years=max_years,
            is_lower_bound=experience_is_lower_bound,
            verified=experience_verified,
        )

        # Blank strings in the JD's education list must not activate the dimension.
        education_requirements = [
            req for req in (job_structured.get("education_requirements") or [])
            if req and str(req).strip()
        ]

        edu_score = score_education(
            candidate_education=candidate_structured.get("education", []),
            required_education=education_requirements,
        )

        location = evaluate_location(
            candidate_city=candidate_raw.city,
            candidate_state=candidate_raw.state,
            candidate_country=candidate_raw.country,
            job_city=job_raw.city,
            job_state=job_raw.state,
            job_country=job_raw.country,
            job_location_text=job_raw.job_location,
            work_type=job_raw.work_type,
            resume_text=resume_text,
        )
        loc_score = location["score"]

        evidence = {
            "skills": {
                "matched": skills_result["matched"],
                "missing": skills_result["missing"],
                "matched_preferred": skills_result.get("matched_preferred", []),
                "missing_preferred": skills_result.get("missing_preferred", []),
                "matched_from_resume_text": skills_result.get("matched_from_text", []),
                "evidence_spans": skills_result.get("evidence", {}),
                "semantic_matches": semantic_matches,
                "search_evidence": search_evidence,
                "candidate_skills_considered": candidate_skills,
            },
            "experience": {
                "candidate_years": candidate_years,
                "required_min": min_years,
                "required_max": max_years,
                "result": classify_experience(candidate_years, min_years, max_years),
                "is_lower_bound": experience_is_lower_bound,
                "is_date_verified": experience_verified,
                "confidence": (
                    "lower_bound_unverified" if experience_is_lower_bound and not experience_verified
                    else "lower_bound" if experience_is_lower_bound
                    else "verified" if experience_verified
                    else "self_declared"
                ),
            },
            "education": {
                "candidate_degrees": [
                    e.get("degree") if isinstance(e, dict) else e
                    for e in candidate_structured.get("education", [])
                ],
                "required": education_requirements,
                "matched": edu_score == 100.0,
            },
            "location": {
                "candidate_location": f"{candidate_raw.city}, {candidate_raw.state}, {candidate_raw.country}",
                "job_location": job_raw.job_location or f"{job_raw.city}, {job_raw.state}, {job_raw.country}",
                "work_type": job_raw.work_type,
                "match_tier": location["tier"],
                "confidence": location["confidence"],
            },
        }

        active_dimensions = []

        if (
            job_structured.get("required_skills") or job_structured.get("preferred_skills")
        ) and skills_result["confidence"] != "no_requirement_stated":
            active_dimensions.append((skills_result["score"], settings.SKILLS_WEIGHT))

        if min_years is not None or max_years is not None:
            active_dimensions.append((exp_score, settings.EXPERIENCE_WEIGHT))

        # Education only participates when the JD states a real requirement; otherwise its
        # weight is dropped and the remaining weights are renormalized below.
        if education_requirements:
            active_dimensions.append((edu_score, settings.EDUCATION_WEIGHT))

        if has_location_requirement(
            job_raw.city, job_raw.state, job_raw.country,
            job_raw.job_location, job_raw.work_type,
        ):
            active_dimensions.append((loc_score, settings.LOCATION_WEIGHT))

        rule_score = combine_weighted_scores(active_dimensions)

        if not await is_candidate_eligible(self.db, candidate_raw.candidate_id):
            return False

        await self._upsert_score(
            candidate_id=candidate_raw.candidate_id,
            job_id=job_raw.job_id,
            rule_score=round(rule_score, 2),
            skills_score=skills_result["score"],
            experience_score=exp_score,
            education_score=edu_score,
            location_score=loc_score,
            embedding_similarity=embedding_sim_pct,
            matched_skills=skills_result["matched"],
            missing_skills=skills_result["missing"],
            evidence=json.dumps(evidence),
        )
        return True

    @staticmethod
    def _semantic_skill_evidence(
        candidate_skills: list[str], job_skills: list[str], resume_text: str
    ) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
        if not job_skills:
            return {}, {}, {}
        if not resume_text.strip():
            return {}, {}, {
                skill: {
                    "closest_span": None,
                    "similarity": None,
                    "threshold": settings.SKILL_EVIDENCE_SIMILARITY_THRESHOLD,
                    "matched": False,
                }
                for skill in job_skills
            }

        spans = split_text_spans(resume_text, settings.SKILL_EVIDENCE_MAX_SPANS)
        texts = list(dict.fromkeys(candidate_skills + job_skills + spans))
        if not spans or not texts:
            return {}, {}, {}

        vectors = EmbeddingService().generate_batch(texts)
        vector_by_text = dict(zip(texts, vectors))

        def similarity(left: list[float], right: list[float]) -> float:
            return math.fsum(a * b for a, b in zip(left, right))

        semantic_matches: dict[str, str] = {}
        text_evidence: dict[str, str] = {}
        search_evidence: dict[str, dict[str, Any]] = {}
        for required in job_skills:
            required_key = normalize_skill(required)
            required_vector = vector_by_text[required]
            skill_match = max(
                (
                    (similarity(required_vector, vector_by_text[candidate]), candidate)
                    for candidate in candidate_skills
                ),
                default=(0.0, ""),
            )
            if skill_match[0] >= settings.SKILL_MATCH_SIMILARITY_THRESHOLD:
                semantic_matches[required_key] = skill_match[1]

            span_match = max(
                (
                    (similarity(required_vector, vector_by_text[span]), span)
                    for span in spans
                ),
                default=(0.0, ""),
            )
            lexical_span = find_skill_evidence(
                required,
                resume_text,
                settings.SKILL_FUZZY_MATCH_THRESHOLD,
                settings.SKILL_EVIDENCE_MAX_SPANS,
            )
            if span_match[0] >= settings.SKILL_EVIDENCE_SIMILARITY_THRESHOLD:
                text_evidence[required_key] = span_match[1]
            elif lexical_span:
                text_evidence[required_key] = lexical_span
            search_evidence[required] = {
                "closest_span": lexical_span or span_match[1],
                "similarity": round(span_match[0], 4),
                "threshold": settings.SKILL_EVIDENCE_SIMILARITY_THRESHOLD,
                "matched": bool(lexical_span) or (
                    span_match[0] >= settings.SKILL_EVIDENCE_SIMILARITY_THRESHOLD
                ),
            }

        return semantic_matches, text_evidence, search_evidence

    async def _upsert_score(
        self, candidate_id, job_id, rule_score, skills_score,
        experience_score, education_score, location_score,
        embedding_similarity, matched_skills, missing_skills, evidence,
    ):
        result = await self.db.execute(
            select(CandidateJobScore).where(
                CandidateJobScore.candidate_id == candidate_id,
                CandidateJobScore.job_id == job_id,
            )
        )
        existing = result.scalar_one_or_none()
        now = datetime.now(timezone.utc)

        if existing:
            existing.rule_score = rule_score
            existing.overall_score = None
            existing.semantic_score = None
            existing.skills_score = skills_score
            existing.experience_score = experience_score
            existing.education_score = education_score
            existing.location_score = location_score
            existing.embedding_similarity = embedding_similarity
            existing.matched_skills = json.dumps(matched_skills)
            existing.missing_skills = json.dumps(missing_skills)
            existing.evidence = evidence
            existing.strengths = None
            existing.weaknesses = None
            existing.recommendation = None
            existing.llm_reviewed = False
            existing.score_source = None
            existing.generated_at = now
        else:
            self.db.add(CandidateJobScore(
                candidate_id=candidate_id,
                job_id=job_id,
                rule_score=rule_score,
                skills_score=skills_score,
                experience_score=experience_score,
                education_score=education_score,
                location_score=location_score,
                embedding_similarity=embedding_similarity,
                matched_skills=json.dumps(matched_skills),
                missing_skills=json.dumps(missing_skills),
                evidence=evidence,
                generated_at=now,
            ))
        await self.db.commit()