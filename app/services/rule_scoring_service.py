import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from time import perf_counter
from typing import Any

from sqlalchemy import exists, func, select, text
from sqlalchemy.exc import SQLAlchemyError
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
from app.services.candidate_eligibility import (
    candidate_eligibility_conditions,
    candidate_eligibility_sql,
    candidate_resume_ready_conditions,
    candidate_resume_ready_sql,
)
from app.core.cache import invalidate_ranked_candidates_cache
from app.observability.metrics import record_rule_score_batch
from app.repositories.postgres.resume_span_embeddings import (
    load_resume_span_embeddings,
    store_resume_span_embeddings,
)

from app.scoring.role_relevance import (
    assess_role, assess_projects, assess_profile, relevant_work,
    skill_usage_factor, family
    )
from app.scoring.weights import category_weights
from app.scoring.employment import assess_employment
from app.scoring.profile_role import classify_profile_family

class RuleScoringService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def score_job_against_all_candidates(
        self,
        job_id: int,
        *,
        progress_callback: Callable[
            [str, int, int | None],
            Awaitable[None],
        ] | None = None,
    ) -> dict:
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

        job_structured = json.loads(job_processed.structured_json)

        # Bulk, Postgres-native similarity for ALL candidates in one query.
        similarities_by_candidate = await self._fetch_bulk_similarities(job_processed.embedding)
        
        job_version = (
            job_raw.last_synced_at,
            job_processed.processed_at,
            job_processed.jd_hash,
        )
        scored, skipped = 0, 0
        page_number = 0
        after_candidate_id = None
        processed_count = 0
        total_count = None

        if progress_callback is not None:
            total_count = (
                await self.db.execute(
                    select(func.count())
                    .select_from(ResumeProcessed)
                    .join(
                        CandidateRaw,
                        CandidateRaw.candidate_id
                        == ResumeProcessed.candidate_id,
                    )
                    .where(
                        ResumeProcessed.structured_json.is_not(None),
                        *candidate_resume_ready_conditions(),
                        *candidate_eligibility_conditions(),
                        ~exists(
                            select(CandidateJobScore.id).where(
                                CandidateJobScore.job_id == job_id,
                                CandidateJobScore.candidate_id
                                == ResumeProcessed.candidate_id,
                                CandidateJobScore.rule_score.is_not(None),
                            )
                        ),
                    )
                )
            ).scalar_one()
            await progress_callback("rule_scoring", 0, total_count)

        while True:
            page_started = perf_counter()
            page_query = (
                select(ResumeProcessed)
                .join(
                    CandidateRaw,
                    CandidateRaw.candidate_id == ResumeProcessed.candidate_id,
                )
                .where(
                    ResumeProcessed.structured_json.is_not(None),
                    *candidate_resume_ready_conditions(),
                    *candidate_eligibility_conditions(),
                    ~exists(
                        select(CandidateJobScore.id).where(
                            CandidateJobScore.job_id == job_id,
                            CandidateJobScore.candidate_id
                            == ResumeProcessed.candidate_id,
                            CandidateJobScore.rule_score.is_not(None),
                        )
                    ),
                )
            )
            if after_candidate_id is not None:
                page_query = page_query.where(
                    ResumeProcessed.candidate_id > after_candidate_id
                )
            page_query_started = perf_counter()
            result = await self.db.execute(
                page_query.order_by(ResumeProcessed.candidate_id).limit(
                    settings.RULE_SCORE_PAGE_SIZE
                )
            )
            page_query_seconds = perf_counter() - page_query_started
            resumes = result.scalars().all()
            if not resumes:
                break
            page_number += 1
            after_candidate_id = resumes[-1].candidate_id
            logger.info(
                f"[rule-score] job={job_id} page={page_number} started "
                f"candidates={len(resumes)} "
                f"candidate_range={resumes[0].candidate_id}-{after_candidate_id}"
            )

            candidate_query_started = perf_counter()
            candidates_result = await self.db.execute(
                select(CandidateRaw).where(
                    CandidateRaw.candidate_id.in_([r.candidate_id for r in resumes]),
                    CandidateRaw.resume_processed.is_(True),
                    *candidate_eligibility_conditions(),
                )
            )
            candidate_query_seconds = perf_counter() - candidate_query_started
            candidates_by_id = {
                c.candidate_id: c for c in candidates_result.scalars().all()
            }

            pending_scores = []
            input_versions: dict[int, tuple] = {}
            pair_started = perf_counter()
            for resume in resumes:
                candidate_raw = candidates_by_id.get(resume.candidate_id)
                if candidate_raw is None:
                    skipped += 1
                    continue

                try:
                    raw_similarity = similarities_by_candidate.get(resume.candidate_id)
                    embedding_sim_pct = (
                        similarity_to_percentage(raw_similarity)
                        if raw_similarity is not None else None
                    )
                    score_values = await self._score_pair(
                        candidate_raw, resume, job_raw, job_processed,
                        job_structured, embedding_sim_pct,
                    )
                except SQLAlchemyError:
                    await self.db.rollback()
                    raise
                except Exception as e:
                    logger.error(
                        f"[rule-score] candidate={resume.candidate_id} job={job_id} failed: {e}"
                    )
                    skipped += 1
                    continue

                if score_values is not None:
                    pending_scores.append(score_values)
                    input_versions[resume.candidate_id] = (
                        candidate_raw.last_synced_at,
                        resume.processed_at,
                        resume.resume_hash,
                    )
                else:
                    skipped += 1

            pair_seconds = perf_counter() - pair_started
            persistence_seconds = 0.0
            if pending_scores:
                persistence_started = perf_counter()
                persisted = await self._persist_score_batch(
                    pending_scores,
                    input_versions=input_versions,
                    job_version=job_version,
                )
                persistence_seconds = perf_counter() - persistence_started
                scored += persisted
                skipped += len(pending_scores) - persisted
                logger.info(
                    f"[rule-score] job={job_id} page={page_number} "
                    f"persisted={persisted} skipped={len(pending_scores) - persisted}"
                )

            processed_count += len(resumes)
            if progress_callback is not None:
                progress_total = max(total_count or processed_count, processed_count)
                await progress_callback(
                    "rule_scoring",
                    processed_count,
                    progress_total,
                )

            logger.info(
                f"[rule-score] job={job_id} page={page_number} completed "
                f"page_seconds={perf_counter() - page_started:.3f} "
                f"page_query_seconds={page_query_seconds:.3f} "
                f"candidate_query_seconds={candidate_query_seconds:.3f} "
                f"pair_seconds={pair_seconds:.3f} "
                f"persistence_seconds={persistence_seconds:.3f}"
            )

            if len(resumes) < settings.RULE_SCORE_PAGE_SIZE:
                break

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

        query = text(f"""
            SELECT rp.candidate_id,
                   1 - (rp.embedding <=> CAST(:job_embedding AS vector)) AS similarity
            FROM resume_processed rp
            JOIN candidate_raw cr ON cr.candidate_id = rp.candidate_id
            WHERE rp.structured_json IS NOT NULL
              AND {candidate_resume_ready_sql('cr', 'rp')}
              AND rp.embedding IS NOT NULL
              AND {candidate_eligibility_sql('cr')}
        """)
        result = await self.db.execute(query, {"job_embedding": job_embedding_str})
        return {row[0]: row[1] for row in result.all()}

    async def _score_pair(
        self, candidate_raw, resume, job_raw, job_processed, job_structured, embedding_sim_pct
    ) -> dict | None:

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
        semantic_matches, text_evidence, search_evidence = (
            await self._semantic_skill_evidence(
                candidate_skills,
                job_skills,
                resume_text,
                db=self.db,
                candidate_id=candidate_raw.candidate_id,
                resume_hash=resume.resume_hash,
            )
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

        job_family = family(job_structured.get("role_family"))
        profile_role = None
        if job_family:
            profile_role = await classify_profile_family(
                candidate_raw.current_designation, candidate_raw.overview
            )
        role = assess_role(candidate_structured, job_structured, profile_role)
        project = assess_projects(candidate_structured, job_family)
        profile_alignment = assess_profile(profile_role, job_family)
        employment = assess_employment(candidate_structured)

        usage_factor = skill_usage_factor(
            skills_result["matched"] + skills_result.get("matched_preferred", []),
            candidate_structured,
            )
        skills_result["score"] = round(skills_result["score"] * usage_factor, 2)

        work = candidate_structured.get("work_experience")
        relevant = relevant_work(work, role["job_family"]) if role else None
        if relevant is not None and len(relevant) < len(work):
            # Some roles are unrelated to this job: count only the relevant ones.
            candidate_years = derive_experience_years(relevant) if relevant else 0.0
        else:
            candidate_years = derive_experience_years(
                work,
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
            "role":role,
            "project": project,
            "profile_alignment": profile_alignment,
            "employment": employment,
            "profile": {
                "designation": candidate_raw.current_designation,
                "overview": (candidate_raw.overview or "")[:500],
                "classification": profile_role,
            },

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
                "usage_factor": round(usage_factor, 2),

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

        weights = category_weights(job_family)
        active_dimensions = []

        if (
            job_structured.get("required_skills") or job_structured.get("preferred_skills")
        ) and skills_result["confidence"] != "no_requirement_stated":
            active_dimensions.append((skills_result["score"], weights["skills"]))

        if min_years is not None or max_years is not None:
            active_dimensions.append((exp_score, weights["experience"]))

        if education_requirements:
            active_dimensions.append((edu_score, weights["education"]))

        if has_location_requirement(
            job_raw.city, job_raw.state, job_raw.country,
            job_raw.job_location, job_raw.work_type,
        ):
            active_dimensions.append((loc_score, weights["location"]))

        if role is not None:
            active_dimensions.append((role["score"], weights["role"]))

        if project is not None:
            active_dimensions.append((project["score"], weights["project"]))

        if profile_alignment is not None:
            active_dimensions.append(
                (profile_alignment["score"], weights["profile"])
            )

        if employment is not None:
            active_dimensions.append((employment["stability_score"], weights["stability"]))
            if employment["progression_score"] is not None:
                active_dimensions.append(
                    (employment["progression_score"], weights["progression"])
                )

        rule_score = combine_weighted_scores(active_dimensions)

        return {
            "candidate_id": candidate_raw.candidate_id,
            "job_id": job_raw.job_id,
            "rule_score": round(rule_score, 2),
            "skills_score": skills_result["score"],
            "experience_score": exp_score,
            "education_score": edu_score,
            "location_score": loc_score,
            "embedding_similarity": embedding_sim_pct,
            "matched_skills": json.dumps(skills_result["matched"]),
            "missing_skills": json.dumps(skills_result["missing"]),
            "evidence": json.dumps(evidence),
            "generated_at": datetime.now(timezone.utc),
        }

    @staticmethod
    async def _semantic_skill_evidence(
        candidate_skills: list[str],
        job_skills: list[str],
        resume_text: str,
        *,
        db: AsyncSession | None = None,
        candidate_id: int | None = None,
        resume_hash: str | None = None,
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

        vector_by_text: dict[str, list[float]] = {}
        loaded_span_vectors: set[str] = set()
        if db is not None and candidate_id is not None and resume_hash:
            loaded_vectors = await load_resume_span_embeddings(
                db,
                candidate_id,
                resume_hash,
                spans,
            )
            vector_by_text.update(loaded_vectors)
            loaded_span_vectors.update(loaded_vectors)

        missing_texts = [text for text in texts if text not in vector_by_text]
        if missing_texts:
            vectors = await asyncio.to_thread(
                EmbeddingService().generate_batch,
                missing_texts,
            )
            vector_by_text.update(zip(missing_texts, vectors))

        if db is not None and candidate_id is not None and resume_hash:
            generated_span_vectors = {
                span: vector_by_text[span]
                for span in spans
                if span not in loaded_span_vectors
            }
            await store_resume_span_embeddings(
                db,
                candidate_id,
                resume_hash,
                generated_span_vectors,
            )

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


    async def _changed_inputs(
        self,
        job_id: int,
        candidate_ids: list[int],
        input_versions: dict[int, tuple],
        job_version: tuple,
    ) -> set[int]:
        """Candidate IDs whose job or resume inputs changed since they were read."""
        job_row = (
            await self.db.execute(
                select(
                    JobRaw.last_synced_at,
                    JobProcessed.processed_at,
                    JobProcessed.jd_hash,
                )
                .join(JobProcessed, JobProcessed.job_id == JobRaw.job_id)
                .where(JobRaw.job_id == job_id)
                .with_for_update(read=True)
            )
        ).one_or_none()
        if job_row is None or tuple(job_row) != job_version:
            return set(candidate_ids)

        rows = await self.db.execute(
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
            .where(CandidateRaw.candidate_id.in_(candidate_ids))
            .with_for_update(read=True)
        )
        current = {row[0]: tuple(row[1:]) for row in rows.all()}
        return {
            cid for cid in candidate_ids
            if current.get(cid) != input_versions.get(cid)
        }

    async def _persist_score_batch(self, score_values: list[dict], *, input_versions: dict[int, tuple] | None = None, job_version: tuple | None = None) -> int:
        job_id = score_values[0]["job_id"]
        batch_size = len(score_values)
        try:
            # One eligibility recheck per batch, right before writing.
            eligible_result = await self.db.execute(
                select(CandidateRaw.candidate_id)
                .join(
                    ResumeProcessed,
                    ResumeProcessed.candidate_id == CandidateRaw.candidate_id,
                )
                .where(
                    CandidateRaw.candidate_id.in_(
                        [row["candidate_id"] for row in score_values]
                    ),
                    *candidate_resume_ready_conditions(),
                    *candidate_eligibility_conditions(),
                )
            )
            eligible_ids = set(eligible_result.scalars().all())
            score_values = [
                row for row in score_values if row["candidate_id"] in eligible_ids
            ]
            if input_versions is not None and job_version is not None and score_values:
                changed = await self._changed_inputs(
                    job_id,
                    [row["candidate_id"] for row in score_values],
                    input_versions,
                    job_version,
                )
                if changed:
                    logger.warning(
                        f"[rule-score] job={job_id} dropping {len(changed)} pair(s) "
                        "whose inputs changed during scoring"
                    )
                    score_values = [
                        row for row in score_values
                        if row["candidate_id"] not in changed
                    ]

            candidate_ids = [row["candidate_id"] for row in score_values]
            result = await self.db.execute(
                select(CandidateJobScore).where(
                    CandidateJobScore.job_id == job_id,
                    CandidateJobScore.candidate_id.in_(candidate_ids),
                )
            )
            existing_by_candidate = {}
            duplicate_candidates = set()
            for score in result.scalars().all():
                if score.candidate_id in existing_by_candidate:
                    duplicate_candidates.add(score.candidate_id)
                existing_by_candidate[score.candidate_id] = score

            persisted = 0
            for values in score_values:
                if values["candidate_id"] in duplicate_candidates:
                    logger.error(
                        "[rule-score] duplicate score rows found for "
                        f"candidate/job={values['candidate_id']}/{values['job_id']}"
                    )
                    continue
                existing = existing_by_candidate.get(values["candidate_id"])
                if existing is not None and existing.rule_score is not None:
                    continue
                if existing is None:
                    self.db.add(CandidateJobScore(**values))
                else:
                    for field in (
                        "rule_score",
                        "skills_score",
                        "experience_score",
                        "education_score",
                        "location_score",
                        "embedding_similarity",
                        "matched_skills",
                        "missing_skills",
                        "evidence",
                        "generated_at",
                    ):
                        setattr(existing, field, values[field])
                    existing.overall_score = None
                    existing.semantic_score = None
                    existing.strengths = None
                    existing.weaknesses = None
                    existing.recommendation = None
                    existing.llm_reviewed = False
                    existing.score_source = None
                persisted += 1
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception(
                f"[rule-score] batch score persistence failed for job={job_id} "
                f"batch_size={batch_size}"
            )
            raise
        if persisted:
            record_rule_score_batch(persisted)
        return persisted