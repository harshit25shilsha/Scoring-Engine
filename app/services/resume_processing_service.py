import asyncio
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.logging import logger
from app.config import settings
from app.core.cache import invalidate_ranked_candidates_cache
from app.database.models import CandidateRaw, ResumeProcessed
from app.embeddings.embedding_service import EmbeddingService
from app.llm.resume_extractor import ResumeExtractor
from app.parsers.resume_parser import extract_text, UnsupportedResumeFormat
from app.parsers.text_cleaner import clean_text
from app.repositories.postgres.score_invalidation import invalidate_candidate_scores
from app.services.s3_service import S3ObjectNotFoundError, S3Service
from app.utils.hashing import hash_content
from app.services.processing_claim_service import (
    ProcessingClaimLost,
    claim_resume,
    owns_resume_claim,
    refresh_resume_claims,
    release_resume_claim,
)
from app.services.candidate_eligibility import is_candidate_eligible
from app.parsers.skill_parser import split_text_spans
from app.repositories.postgres.resume_span_embeddings import (
    store_resume_span_embeddings,
)


class ResumeProcessingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.s3 = S3Service()
        self.extractor = ResumeExtractor()
        self.embedder = EmbeddingService()

    # ---------- Phase 1: I/O-bound, safe to run concurrently (no Groq) ----------

    def fetch_and_clean_sync(self, resume_file_url: str, resume_file_name: str) -> dict:
        """
        Blocking: S3 download + text extraction + cleaning.
        Call via asyncio.to_thread() for concurrent execution across candidates.
        Raises UnsupportedResumeFormat or generic Exception on failure.
        """
        file_bytes, source_fingerprint = self.s3.download_file_with_fingerprint(
            resume_file_url
        )
        content_hash = hash_content(file_bytes)
        raw_text = extract_text(file_bytes, resume_file_name)
        cleaned = clean_text(raw_text)
        return {
            "raw_text": raw_text,
            "cleaned_text": cleaned,
            "content_hash": content_hash,
            "source_fingerprint": source_fingerprint,
        }

    # ---------- Phase 2: Groq-dependent, must stay serialized/rate-limited ----------

    async def structure_and_store(
        self,
        candidate_id: int,
        raw_text: str,
        cleaned: str,
        content_hash: str,
        *,
        source_fingerprint: str | None = None,
        claim_owner: str | None = None,
    ) -> dict:
        if claim_owner is not None and await refresh_resume_claims(
            self.db, [candidate_id], claim_owner
        ) == 0:
            return {"candidate_id": candidate_id, "status": "claim_lost"}

        if not cleaned.strip():
            return await self.record_processing_failure(
                candidate_id,
                claim_owner,
                "No text could be extracted from the resume; the file may be image-only or empty.",
            )

        existing = await self.db.get(ResumeProcessed, candidate_id)
        if (
            existing
            and existing.resume_hash == content_hash
            and existing.structured_json
            and existing.parse_status == "STRUCTURED"
        ):
            if existing.resume_source_fingerprint != source_fingerprint:
                existing.resume_source_fingerprint = source_fingerprint
                await self.db.commit()
            logger.info(f"[resume] candidate={candidate_id} unchanged, skipping")
            await self._mark_candidate_processed(candidate_id, True, claim_owner)
            return {"candidate_id": candidate_id, "status": "unchanged"}

        structured = None
        structured_error = None
        try:
            structured = await asyncio.to_thread(self.extractor.extract, cleaned)
        except Exception as e:
            structured_error = str(e)
            logger.error(f"[groq] structuring failed for candidate={candidate_id}: {e}")

        embedding_vector = None
        span_embeddings = {}
        if structured:
            try:
                embedding_vector = await asyncio.to_thread(
                    self.embedder.generate,
                    cleaned,
                )
            except Exception as e:
                logger.error(f"[embeddings] failed for candidate={candidate_id}: {e}")
            try:
                spans = split_text_spans(
                    cleaned,
                    settings.SKILL_EVIDENCE_MAX_SPANS,
                )
                vectors = await asyncio.to_thread(
                    self.embedder.generate_batch,
                    spans,
                )
                span_embeddings = dict(zip(spans, vectors))
            except Exception as e:
                logger.error(
                    f"[embeddings] span embedding failed for candidate={candidate_id}: {e}"
                )

        if claim_owner is not None and await refresh_resume_claims(
            self.db, [candidate_id], claim_owner
        ) == 0:
            return {"candidate_id": candidate_id, "status": "claim_lost"}

        await self._store_result(
            candidate_id=candidate_id,
            resume_text=raw_text,
            cleaned_text=cleaned,
            structured_json=json.dumps(structured) if structured else None,
            embedding=embedding_vector,
            resume_hash=content_hash,
            source_fingerprint=source_fingerprint,
            parse_status="STRUCTURED" if structured else "PARSED_ONLY",
            parse_error=structured_error,
            span_embeddings=span_embeddings,
        )
        await self._mark_candidate_processed(
            candidate_id,
            bool(structured),
            claim_owner,
        )

        logger.info(
            f"[resume] candidate={candidate_id} processed, "
            f"structured={bool(structured)}, embedded={bool(embedding_vector)}"
        )
        return {
            "candidate_id": candidate_id,
            "status": "structured" if structured else "parsed_only",
            "text_length": len(cleaned),
            "embedded": bool(embedding_vector),
        }

    # ---------- Original single-record entry point (used by API + unchanged) ----------

    async def process_candidate(
        self, candidate_id: int, claim_owner: str | None = None
    ) -> dict:
        candidate = await self.db.get(CandidateRaw, candidate_id)

        if candidate is None:
            return {"candidate_id": candidate_id, "status": "not_found"}

        if not await is_candidate_eligible(self.db, candidate_id):
            return {"candidate_id": candidate_id, "status": "candidate_not_eligible"}

        if not candidate.resume_file_url or not candidate.resume_file_name:
            return {"candidate_id": candidate_id, "status": "no_resume"}

        owner_id = claim_owner
        if owner_id is None:
            owner_id = uuid.uuid4().hex
            if not await claim_resume(self.db, candidate_id, owner_id):
                return {"candidate_id": candidate_id, "status": "already_processing"}
        elif not await owns_resume_claim(self.db, candidate_id, owner_id):
            return {"candidate_id": candidate_id, "status": "claim_lost"}

        try:
            candidate = await self.db.get(CandidateRaw, candidate_id)
            if candidate is None:
                return {"candidate_id": candidate_id, "status": "not_found"}

            fetched = await asyncio.to_thread(
                self.fetch_and_clean_sync,
                candidate.resume_file_url,
                candidate.resume_file_name,
            )
            return await self.structure_and_store(
                candidate_id,
                fetched["raw_text"],
                fetched["cleaned_text"],
                fetched["content_hash"],
                source_fingerprint=fetched.get("source_fingerprint"),
                claim_owner=owner_id,
            )

        except ProcessingClaimLost:
            logger.warning(f"[resume] candidate={candidate_id} processing claim was lost")
            return {"candidate_id": candidate_id, "status": "claim_lost"}

        except S3ObjectNotFoundError as e:
            return await self.record_source_missing(candidate_id, owner_id, e)

        except UnsupportedResumeFormat as e:
            return await self.record_unsupported_format(
                candidate_id,
                owner_id,
                e,
            )

        except Exception as e:
            return await self.record_processing_failure(
                candidate_id,
                owner_id,
                e,
            )
        finally:
            await release_resume_claim(self.db, candidate_id, owner_id)

    async def record_source_missing(
        self,
        candidate_id: int,
        claim_owner: str,
        error: Exception | str,
    ) -> dict:
        return await self._record_processing_error(
            candidate_id,
            claim_owner,
            error,
            parse_status="SOURCE_MISSING",
            candidate_processed=True,
            status="source_missing",
        )

    async def record_unsupported_format(
        self,
        candidate_id: int,
        claim_owner: str,
        error: Exception | str,
    ) -> dict:
        return await self._record_processing_error(
            candidate_id,
            claim_owner,
            error,
            parse_status="UNSUPPORTED_FORMAT",
            candidate_processed=True,
            status="unsupported_format",
        )

    async def record_processing_failure(
        self,
        candidate_id: int,
        claim_owner: str | None,
        error: Exception | str,
    ) -> dict:
        return await self._record_processing_error(
            candidate_id,
            claim_owner,
            error,
            parse_status="FAILED",
            candidate_processed=False,
            status="failed",
        )

    async def _record_processing_error(
        self,
        candidate_id: int,
        claim_owner: str | None,
        error: Exception | str,
        *,
        parse_status: str,
        candidate_processed: bool,
        status: str,
    ) -> dict:
        if claim_owner is not None:
            if await refresh_resume_claims(
                self.db,
                [candidate_id],
                claim_owner,
            ) == 0:
                logger.warning(
                    f"[resume] candidate={candidate_id} processing claim was lost"
                )
                return {"candidate_id": candidate_id, "status": "claim_lost"}

        error_message = str(error)
        await self._store_result(
            candidate_id=candidate_id,
            resume_text=None,
            cleaned_text=None,
            structured_json=None,
            embedding=None,
            resume_hash=None,
            source_fingerprint=None,
            parse_status=parse_status,
            parse_error=error_message,
        )
        await self._mark_candidate_processed(
            candidate_id,
            candidate_processed,
            claim_owner=claim_owner,
        )

        log = logger.warning if candidate_processed else logger.error
        log(
            f"[resume] candidate={candidate_id} status={status}: "
            f"{error_message}"
        )
        return {
            "candidate_id": candidate_id,
            "status": status,
            "error": error_message,
        }

    async def _store_result(
        self, candidate_id, resume_text, cleaned_text, structured_json,
        embedding, resume_hash, parse_status, parse_error,
        source_fingerprint=None, span_embeddings=None,
    ):
        existing = await self.db.get(ResumeProcessed, candidate_id)
        now = datetime.now(timezone.utc)
        processing_result_changed = (
            existing is None
            or existing.structured_json != structured_json
            or existing.parse_status != parse_status
            or existing.resume_hash != resume_hash
        )

        if existing:
            existing.resume_text = resume_text
            existing.cleaned_text = cleaned_text
            existing.structured_json = structured_json
            existing.embedding = embedding
            existing.resume_hash = resume_hash
            existing.resume_source_fingerprint = source_fingerprint
            existing.parse_status = parse_status
            existing.parse_error = parse_error
            existing.processed_at = now
        else:
            self.db.add(ResumeProcessed(
                candidate_id=candidate_id, resume_text=resume_text, cleaned_text=cleaned_text,
                structured_json=structured_json, embedding=embedding, resume_hash=resume_hash,
                resume_source_fingerprint=source_fingerprint,
                parse_status=parse_status, parse_error=parse_error, processed_at=now,
            ))

        if resume_hash and span_embeddings:
            await store_resume_span_embeddings(
                self.db,
                candidate_id,
                resume_hash,
                span_embeddings,
            )

        affected_job_ids = []
        if processing_result_changed:
            affected_job_ids = await invalidate_candidate_scores(
                self.db, [candidate_id]
            )
        await self.db.commit()
        for job_id in affected_job_ids:
            await invalidate_ranked_candidates_cache(job_id)

    async def _mark_candidate_processed(
        self,
        candidate_id: int,
        value: bool,
        claim_owner: str | None = None,
    ):
        statement = (
            update(CandidateRaw).where(CandidateRaw.candidate_id == candidate_id)
        )
        if claim_owner is not None:
            statement = statement.where(
                CandidateRaw.resume_processing_owner == claim_owner
            )
        if claim_owner is not None:
            statement = statement.values(
                resume_processed=value,
                resume_processing_owner=None,
                resume_processing_claimed_at=None,
            )
        else:
            statement = statement.values(resume_processed=value)
        result = await self.db.execute(statement)
        await self.db.commit()
        if claim_owner is not None and not result.rowcount:
            raise ProcessingClaimLost(
                f"Candidate {candidate_id} is no longer owned by this processor"
            )