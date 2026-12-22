import asyncio
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.logging import logger
from app.database.models import JobRaw, JobProcessed
from app.core.cache import invalidate_ranked_candidates_cache
from app.embeddings.embedding_service import EmbeddingService
from app.llm.jd_extractor import JDExtractor
from app.parsers.text_cleaner import clean_text
from app.utils.hashing import hash_text
from app.services.job_eligibility import is_job_posted
from app.repositories.postgres.score_invalidation import invalidate_job_scores
from app.services.processing_claim_service import (
    ProcessingClaimLost,
    claim_job,
    owns_job_claim,
    refresh_job_claims,
    release_job_claim,
)

MIN_JD_LENGTH_FOR_SKILLS_CHECK = 150  # chars — below this, a JD is genuinely too short to expect skills

class JobProcessingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.extractor = JDExtractor()
        self.embedder = EmbeddingService()

    async def process_job(
        self, job_id: int, claim_owner: str | None = None
    ) -> dict:
        job = await self.db.get(JobRaw, job_id)

        if job is None:
            return {"job_id": job_id, "status": "not_found"}

        if not await is_job_posted(self.db, job_id):
            logger.info(f"[job] skipping processing for job={job_id}, status is not POSTED")
            return {"job_id": job_id, "status": "job_not_eligible"}

        owner_id = claim_owner
        if owner_id is None:
            owner_id = uuid.uuid4().hex
            if not await claim_job(self.db, job_id, owner_id):
                return {"job_id": job_id, "status": "already_processing"}
        elif not await owns_job_claim(self.db, job_id, owner_id):
            return {"job_id": job_id, "status": "claim_lost"}

        try:
            return await self._process_claimed_job(job_id, owner_id)
        except ProcessingClaimLost:
            logger.warning(f"[job] job={job_id} processing claim was lost")
            return {"job_id": job_id, "status": "claim_lost"}
        finally:
            await release_job_claim(self.db, job_id, owner_id)

    async def _process_claimed_job(self, job_id: int, claim_owner: str) -> dict:
        job = await self.db.get(JobRaw, job_id)

        if job is None:
            return {"job_id": job_id, "status": "not_found"}

        if not await is_job_posted(self.db, job_id):
            logger.info(f"[job] skipping processing for job={job_id}, status is not POSTED")
            return {"job_id": job_id, "status": "job_not_eligible"}

        if not job.job_description:
            return {"job_id": job_id, "status": "no_description"}

        content_hash = hash_text(job.job_description)

        existing = await self.db.get(JobProcessed, job_id)
        if (
            existing
            and existing.jd_hash == content_hash
            and existing.structured_json
            and existing.parse_status == "STRUCTURED"
        ):
            logger.info(f"[job] job={job_id} unchanged, skipping")
            if not await is_job_posted(self.db, job_id):
                return {"job_id": job_id, "status": "job_not_eligible"}
            await self._mark_job_processed(job_id, True, claim_owner)
            return {"job_id": job_id, "status": "unchanged"}

        cleaned = clean_text(job.job_description)

        structured = None
        structured_error = None
        try:
            structured = await asyncio.to_thread(self.extractor.extract, cleaned)
        except Exception as e:
            structured_error = str(e)
            logger.error(f"[groq] JD structuring failed for job={job_id}: {e}")

        skills_extraction_uncertain = (
            bool(cleaned) and len(cleaned) >= MIN_JD_LENGTH_FOR_SKILLS_CHECK
            and structured is not None
            and not structured.get("required_skills")
        )

        embedding_vector = None
        if structured:
            try:
                embedding_vector = await asyncio.to_thread(
                    self.embedder.generate,
                    cleaned,
                )
            except Exception as e:
                logger.error(f"[embeddings] failed for job={job_id}: {e}")

        if not await is_job_posted(self.db, job_id):
            logger.info(f"[job] discarding result for job={job_id}, status is not POSTED")
            return {"job_id": job_id, "status": "job_not_eligible"}

        if await refresh_job_claims(self.db, [job_id], claim_owner) == 0:
            raise ProcessingClaimLost(
                f"Job {job_id} is no longer owned by this processor"
            )

        await self._store_result(
            job_id=job_id,
            cleaned_jd=cleaned,
            structured_json=json.dumps(structured) if structured else None,
            embedding=embedding_vector,
            jd_hash=content_hash,
            parse_status="STRUCTURED" if structured else "PARSED_ONLY",
            parse_error=structured_error,
            skills_extraction_uncertain=skills_extraction_uncertain,
        )

        await self._mark_job_processed(
            job_id,
            bool(structured),
            claim_owner,
        )

        logger.info(
            f"[job] job={job_id} processed, "
            f"structured={bool(structured)}, embedded={bool(embedding_vector)}"
        )
        return {
            "job_id": job_id,
            "status": "structured" if structured else "parsed_only",
            "text_length": len(cleaned),
            "embedded": bool(embedding_vector),
        }

    async def _store_result(
        self, job_id, cleaned_jd, structured_json, embedding,
        jd_hash, parse_status, parse_error, skills_extraction_uncertain
    ):
        existing = await self.db.get(JobProcessed, job_id)
        now = datetime.now(timezone.utc)
        processing_result_changed = (
            existing is None
            or existing.structured_json != structured_json
            or existing.embedding != embedding
            or existing.jd_hash != jd_hash
            or existing.parse_status != parse_status
            or existing.skills_extraction_uncertain != skills_extraction_uncertain
        )

        if existing:
            existing.cleaned_jd = cleaned_jd
            existing.structured_json = structured_json
            existing.embedding = embedding
            existing.jd_hash = jd_hash
            existing.parse_status = parse_status
            existing.parse_error = parse_error
            existing.skills_extraction_uncertain = skills_extraction_uncertain
            existing.processed_at = now
        else:
            self.db.add(JobProcessed(
                job_id=job_id,
                cleaned_jd=cleaned_jd,
                structured_json=structured_json,
                embedding=embedding,
                jd_hash=jd_hash,
                parse_status=parse_status,
                parse_error=parse_error,
                skills_extraction_uncertain=skills_extraction_uncertain,
                processed_at=now,
            ))
        affected_job_ids = []
        if processing_result_changed:
            affected_job_ids = await invalidate_job_scores(self.db, [job_id])
        await self.db.commit()
        for affected_job_id in affected_job_ids:
            await invalidate_ranked_candidates_cache(affected_job_id)

    async def _mark_job_processed(
        self,
        job_id: int,
        value: bool,
        claim_owner: str | None = None,
    ):
        statement = update(JobRaw).where(JobRaw.job_id == job_id)
        if claim_owner is not None:
            statement = statement.where(JobRaw.jd_processing_owner == claim_owner)
            statement = statement.values(
                jd_processed=value,
                jd_processing_owner=None,
                jd_processing_claimed_at=None,
            )
        else:
            statement = statement.values(jd_processed=value)
        result = await self.db.execute(
            statement
        )
        await self.db.commit()
        if claim_owner is not None and not result.rowcount:
            raise ProcessingClaimLost(
                f"Job {job_id} is no longer owned by this processor"
            )
