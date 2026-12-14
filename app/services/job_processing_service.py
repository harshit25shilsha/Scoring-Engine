import json
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.logging import logger
from app.database.models import JobRaw, JobProcessed
from app.embeddings.embedding_service import EmbeddingService
from app.llm.jd_extractor import JDExtractor
from app.parsers.text_cleaner import clean_text
from app.utils.hashing import hash_text
from app.services.job_eligibility import is_job_posted

MIN_JD_LENGTH_FOR_SKILLS_CHECK = 150  # chars — below this, a JD is genuinely too short to expect skills

class JobProcessingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.extractor = JDExtractor()
        self.embedder = EmbeddingService()

    async def process_job(self, job_id: int) -> dict:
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
        if existing and existing.jd_hash == content_hash:
            logger.info(f"[job] job={job_id} unchanged, skipping")
            if not await is_job_posted(self.db, job_id):
                return {"job_id": job_id, "status": "job_not_eligible"}
            await self._mark_job_processed(job_id, True)
            return {"job_id": job_id, "status": "unchanged"}

        cleaned = clean_text(job.job_description)

        structured = None
        structured_error = None
        try:
            structured = self.extractor.extract(cleaned)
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
                embedding_vector = self.embedder.generate(cleaned)
            except Exception as e:
                logger.error(f"[embeddings] failed for job={job_id}: {e}")

        if not await is_job_posted(self.db, job_id):
            logger.info(f"[job] discarding result for job={job_id}, status is not POSTED")
            return {"job_id": job_id, "status": "job_not_eligible"}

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

        if structured:
            await self._mark_job_processed(job_id, True)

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
        await self.db.commit()

    async def _mark_job_processed(self, job_id: int, value: bool):
        await self.db.execute(
            update(JobRaw)
            .where(JobRaw.job_id == job_id)
            .values(jd_processed=value)
        )
        await self.db.commit()
