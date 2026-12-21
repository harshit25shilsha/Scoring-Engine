import asyncio
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.config.logging import logger
from app.database.models import CandidateRaw, JobRaw
from app.parsers.resume_parser import UnsupportedResumeFormat
from app.services.resume_processing_service import ResumeProcessingService
from app.services.job_processing_service import JobProcessingService
from app.services.job_eligibility import is_job_posted
from app.services.s3_service import S3ObjectNotFoundError
from app.services.processing_claim_service import (
    claim_pending_jobs,
    claim_pending_resumes,
    claim_job,
    refresh_job_claims,
    refresh_resume_claims,
    release_job_claim,
    release_resume_claim,
)

FETCH_CONCURRENCY = 5  # concurrent S3 downloads/extractions — I/O-bound, no Groq involved
CLAIM_BATCH_SIZE = 50


class BatchProcessingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.resume_service = ResumeProcessingService(db)
        self.job_service = JobProcessingService(db)

    async def process_all_resumes(self) -> dict:
        logger.info("[batch] resume backfill starting")
        succeeded, failed, skipped = [], [], []
        total_pending = 0
        after_id = None

        while True:
            owner_id = uuid.uuid4().hex
            candidate_ids = await claim_pending_resumes(
                self.db,
                owner_id,
                limit=CLAIM_BATCH_SIZE,
                after_id=after_id,
            )
            if not candidate_ids:
                break

            total_pending += len(candidate_ids)
            after_id = max(candidate_ids)
            logger.info(f"[batch] claimed {len(candidate_ids)} pending resumes")

            for idx, candidate_id in enumerate(candidate_ids, start=1):
                await refresh_resume_claims(
                    self.db, candidate_ids[idx - 1 :], owner_id
                )
                try:
                    outcome = await self.resume_service.process_candidate(
                        candidate_id,
                        claim_owner=owner_id,
                    )
                    status = outcome.get("status")

                    if status == "structured":
                        succeeded.append(candidate_id)
                    elif status in ("unchanged", "no_resume"):
                        skipped.append(candidate_id)
                    else:
                        failed.append({"candidate_id": candidate_id, "reason": status})

                    logger.info(
                        f"[batch] candidate={candidate_id} status={status}"
                    )

                except Exception as e:
                    await self.db.rollback()
                    failed.append({"candidate_id": candidate_id, "reason": str(e)})
                    logger.error(f"[batch] resume candidate={candidate_id} crashed: {e}")
                finally:
                    await release_resume_claim(self.db, candidate_id, owner_id)

                await asyncio.sleep(settings.GROQ_BATCH_DELAY_SECONDS)

        summary = {
            "total_pending": total_pending, "succeeded": len(succeeded),
            "skipped": len(skipped), "failed": len(failed), "failed_details": failed,
            "failed_ids": [item["candidate_id"] for item in failed],
            "status": "partial" if failed else "completed",
        }
        logger.info(f"[batch] resume backfill complete — {summary}")
        return summary

    async def process_all_resumes_parallel_fetch(self) -> dict:
        """
        Two-phase resume backfill:
        Phase 1 — download + extract + clean CONCURRENTLY (I/O-bound, no Groq, safe to parallelize).
        Phase 2 — Groq structuring + embedding, SEQUENTIALLY with rate-limit delay (unchanged pacing).
        This speeds up large backfills without increasing Groq call rate at all.
        """
        logger.info(
            f"[batch-parallel] resume backfill starting — "
            f"fetch_concurrency={FETCH_CONCURRENCY}"
        )
        succeeded, failed, skipped = [], [], []
        total_pending = 0
        after_id = None

        while True:
            owner_id = uuid.uuid4().hex
            candidate_ids = await claim_pending_resumes(
                self.db,
                owner_id,
                limit=FETCH_CONCURRENCY,
                after_id=after_id,
            )
            if not candidate_ids:
                break

            total_pending += len(candidate_ids)
            after_id = max(candidate_ids)
            result = await self.db.execute(
                select(CandidateRaw).where(
                    CandidateRaw.candidate_id.in_(candidate_ids)
                )
            )
            candidates_by_id = {
                candidate.candidate_id: candidate
                for candidate in result.scalars().all()
            }
            candidates = [
                candidates_by_id[candidate_id]
                for candidate_id in candidate_ids
                if candidate_id in candidates_by_id
            ]

            semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

            async def fetch_one(candidate):
                async with semaphore:
                    try:
                        fetched = await asyncio.to_thread(
                            self.resume_service.fetch_and_clean_sync,
                            candidate.resume_file_url,
                            candidate.resume_file_name,
                        )
                        return {
                            "candidate_id": candidate.candidate_id,
                            "fetched": fetched,
                            "error": None,
                        }
                    except Exception as e:
                        return {
                            "candidate_id": candidate.candidate_id,
                            "fetched": None,
                            "error": e,
                        }

            fetch_results = await asyncio.gather(
                *[fetch_one(candidate) for candidate in candidates]
            )
            logger.info(
                f"[batch-parallel] fetch phase complete — "
                f"{len(fetch_results)} attempted"
            )

            for item in fetch_results:
                candidate_id = item["candidate_id"]
                await refresh_resume_claims(self.db, candidate_ids, owner_id)

                try:
                    if item["error"]:
                        error = item["error"]
                        if isinstance(error, S3ObjectNotFoundError):
                            outcome = await self.resume_service.record_source_missing(
                                candidate_id,
                                owner_id,
                                error,
                            )
                        elif isinstance(error, UnsupportedResumeFormat):
                            outcome = (
                                await self.resume_service.record_unsupported_format(
                                    candidate_id,
                                    owner_id,
                                    error,
                                )
                            )
                        else:
                            outcome = (
                                await self.resume_service.record_processing_failure(
                                    candidate_id,
                                    owner_id,
                                    error,
                                )
                            )

                        if outcome["status"] == "claim_lost":
                            reason = "claim_lost"
                        else:
                            reason = str(error)
                        failed.append({"candidate_id": candidate_id, "reason": reason})
                        logger.error(
                            f"[batch-parallel] candidate={candidate_id} "
                            f"fetch failed: {error}"
                        )
                    else:
                        fetched = item["fetched"]
                        outcome = await self.resume_service.structure_and_store(
                            candidate_id,
                            fetched["raw_text"],
                            fetched["cleaned_text"],
                            fetched["content_hash"],
                            source_fingerprint=fetched.get("source_fingerprint"),
                            claim_owner=owner_id,
                        )
                        status = outcome.get("status")

                        if status == "structured":
                            succeeded.append(candidate_id)
                        elif status == "unchanged":
                            skipped.append(candidate_id)
                        else:
                            failed.append(
                                {"candidate_id": candidate_id, "reason": status}
                            )

                        logger.info(
                            f"[batch-parallel] candidate={candidate_id} status={status}"
                        )
                except Exception as e:
                    await self.db.rollback()
                    failed.append({"candidate_id": candidate_id, "reason": str(e)})
                    logger.error(
                        f"[batch-parallel] candidate={candidate_id} "
                        f"structuring crashed: {e}"
                    )
                finally:
                    await release_resume_claim(self.db, candidate_id, owner_id)

                await asyncio.sleep(settings.GROQ_BATCH_DELAY_SECONDS)

            for candidate_id in set(candidate_ids) - set(candidates_by_id):
                await release_resume_claim(self.db, candidate_id, owner_id)

        summary = {
            "total_pending": total_pending, "succeeded": len(succeeded),
            "skipped": len(skipped), "failed": len(failed), "failed_details": failed,
            "failed_ids": [item["candidate_id"] for item in failed],
            "status": "partial" if failed else "completed",
        }
        logger.info(f"[batch-parallel] resume backfill complete — {summary}")
        return summary

    # Job descriptions are already in PostgreSQL, so parallel fetching would not help.
    async def process_all_jobs(self) -> dict:
        logger.info("[batch] job backfill starting")
        succeeded, failed, skipped = [], [], []
        total_pending = 0
        after_id = None

        while True:
            owner_id = uuid.uuid4().hex
            job_ids = await claim_pending_jobs(
                self.db,
                owner_id,
                limit=CLAIM_BATCH_SIZE,
                after_id=after_id,
            )
            if not job_ids:
                break

            total_pending += len(job_ids)
            after_id = max(job_ids)
            logger.info(f"[batch] claimed {len(job_ids)} pending jobs")

            for idx, job_id in enumerate(job_ids, start=1):
                await refresh_job_claims(self.db, job_ids[idx - 1 :], owner_id)
                try:
                    outcome = await self.job_service.process_job(
                        job_id,
                        claim_owner=owner_id,
                    )
                    status = outcome.get("status")

                    if status == "structured":
                        succeeded.append(job_id)
                    elif status in ("unchanged", "no_description", "job_not_eligible"):
                        skipped.append(job_id)
                    else:
                        failed.append({"job_id": job_id, "reason": status})

                    logger.info(f"[batch] job={job_id} status={status}")

                except Exception as e:
                    await self.db.rollback()
                    failed.append({"job_id": job_id, "reason": str(e)})
                    logger.error(f"[batch] job={job_id} crashed: {e}")
                finally:
                    await release_job_claim(self.db, job_id, owner_id)

                await asyncio.sleep(settings.GROQ_BATCH_DELAY_SECONDS)

        summary = {
            "total_pending": total_pending, "succeeded": len(succeeded),
            "skipped": len(skipped), "failed": len(failed), "failed_details": failed,
            "failed_ids": [item["job_id"] for item in failed],
            "status": "partial" if failed else "completed",
        }
        logger.info(f"[batch] job backfill complete — {summary}")
        return summary
    
    
    async def retry_failed_job_structuring(self) -> dict:
        """
        Re-attempts Groq structuring + embedding for jobs stuck at PARSED_ONLY,
        without re-fetching or re-cleaning the JD text (already correct, unchanged).
        """
        from sqlalchemy import select as sa_select
        from app.database.models import JobProcessed
        import json as _json

        result = await self.db.execute(
            sa_select(JobProcessed)
            .join(JobRaw, JobRaw.job_id == JobProcessed.job_id)
            .where(
                JobProcessed.parse_status == "PARSED_ONLY",
                JobRaw.job_status.is_(True),
                JobRaw.jobs_posted_status == "POSTED",
            )
        )
        pending = result.scalars().all()

        logger.info(f"[retry] job structuring retry starting — {len(pending)} pending")

        succeeded, failed = 0, 0
        failed_ids = []

        for row in pending:
            owner_id = uuid.uuid4().hex
            if not await claim_job(
                self.db,
                row.job_id,
                owner_id,
                pending_only=True,
            ):
                continue

            try:
                await refresh_job_claims(self.db, [row.job_id], owner_id)
                job = await self.db.get(JobRaw, row.job_id)
                if job is None:
                    continue
                if not await is_job_posted(self.db, row.job_id):
                    logger.info(
                        f"[retry] skipping job={row.job_id}, status is not POSTED"
                    )
                    continue

                structured = await asyncio.to_thread(
                    self.job_service.extractor.extract,
                    row.cleaned_jd,
                )
                embedding_vector = await asyncio.to_thread(
                    self.job_service.embedder.generate,
                    row.cleaned_jd,
                )

                if not await is_job_posted(self.db, row.job_id):
                    logger.info(
                        f"[retry] discarding result for job={row.job_id}, "
                        "status is not POSTED"
                    )
                    continue

                if await refresh_job_claims(self.db, [row.job_id], owner_id) == 0:
                    logger.warning(
                        f"[retry] job={row.job_id} processing claim was lost"
                    )
                    continue

                row.structured_json = _json.dumps(structured)
                row.embedding = embedding_vector
                row.parse_status = "STRUCTURED"
                row.parse_error = None
                await self.db.commit()

                await self.job_service._mark_job_processed(
                    row.job_id,
                    True,
                    claim_owner=owner_id,
                )
                succeeded += 1
                logger.info(f"[retry] job={row.job_id} structured successfully")

            except Exception as e:
                await self.db.rollback()
                failed += 1
                failed_ids.append(row.job_id)
                logger.error(f"[retry] job={row.job_id} still failing: {e}")
            finally:
                await release_job_claim(self.db, row.job_id, owner_id)

            await asyncio.sleep(settings.GROQ_BATCH_DELAY_SECONDS)

        summary = {
            "total_pending": len(pending),
            "succeeded": succeeded,
            "failed": failed,
            "failed_ids": failed_ids,
            "status": "partial" if failed else "completed",
        }
        logger.info(f"[retry] job structuring retry complete — {summary}")
        return summary