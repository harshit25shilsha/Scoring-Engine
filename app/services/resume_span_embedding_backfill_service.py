import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import ResumeProcessed
from app.database.postgres import PostgresSessionLocal
from app.embeddings.embedding_service import EmbeddingService
from app.parsers.skill_parser import split_text_spans
from app.repositories.postgres.resume_span_embeddings import (
    store_resume_span_embeddings,
)


async def backfill_resume_span_embeddings(
    db: AsyncSession,
    *,
    commit_batch_size: int = 100,
) -> dict[str, int]:
    if commit_batch_size < 1:
        raise ValueError("commit_batch_size must be at least 1")

    result = await db.execute(
        select(ResumeProcessed).where(
            ResumeProcessed.parse_status == "STRUCTURED",
            ResumeProcessed.resume_hash.is_not(None),
        )
    )
    resumes = result.scalars().all()
    embedder = EmbeddingService()
    processed_candidates = 0
    stored_spans = 0

    for resume in resumes:
        resume_text = resume.cleaned_text or resume.resume_text or ""
        spans = split_text_spans(
            resume_text,
            settings.SKILL_EVIDENCE_MAX_SPANS,
        )
        if not spans:
            continue

        vectors = await asyncio.to_thread(embedder.generate_batch, spans)
        await store_resume_span_embeddings(
            db,
            resume.candidate_id,
            resume.resume_hash,
            dict(zip(spans, vectors)),
        )
        processed_candidates += 1
        stored_spans += len(spans)

        if processed_candidates % commit_batch_size == 0:
            await db.commit()

    await db.commit()
    return {
        "candidates": processed_candidates,
        "spans": stored_spans,
    }


async def main() -> None:
    async with PostgresSessionLocal() as db:
        result = await backfill_resume_span_embeddings(db)
        print(
            f"[resume-span-backfill] candidates={result['candidates']} "
            f"spans={result['spans']}"
        )


if __name__ == "__main__":
    asyncio.run(main())
