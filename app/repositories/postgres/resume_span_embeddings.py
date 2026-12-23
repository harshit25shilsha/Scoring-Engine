from collections.abc import Sequence
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import ResumeSpanEmbedding


def _span_hash(span: str) -> str:
    return sha256(span.encode("utf-8")).hexdigest()


async def load_resume_span_embeddings(
    db: AsyncSession,
    candidate_id: int,
    resume_hash: str,
    spans: Sequence[str],
) -> dict[str, list[float]]:
    if not spans:
        return {}

    hash_to_span = {_span_hash(span): span for span in spans}
    result = await db.execute(
        select(
            ResumeSpanEmbedding.span_hash,
            ResumeSpanEmbedding.embedding,
        ).where(
            ResumeSpanEmbedding.candidate_id == candidate_id,
            ResumeSpanEmbedding.resume_hash == resume_hash,
            ResumeSpanEmbedding.model_name == settings.EMBEDDING_MODEL_NAME,
            ResumeSpanEmbedding.embedding_dimensions
            == settings.EMBEDDINGS_DIMENSIONS,
            ResumeSpanEmbedding.span_hash.in_(hash_to_span),
        )
    )
    return {
        hash_to_span[row[0]]: list(row[1])
        for row in result.all()
        if row[0] in hash_to_span
    }


async def store_resume_span_embeddings(
    db: AsyncSession,
    candidate_id: int,
    resume_hash: str,
    vectors: dict[str, list[float]],
) -> None:
    if not vectors:
        return

    statement = insert(ResumeSpanEmbedding).values([
        {
            "candidate_id": candidate_id,
            "resume_hash": resume_hash,
            "model_name": settings.EMBEDDING_MODEL_NAME,
            "embedding_dimensions": settings.EMBEDDINGS_DIMENSIONS,
            "span_hash": _span_hash(span),
            "span_text": span,
            "embedding": vector,
        }
        for span, vector in vectors.items()
    ])
    statement = statement.on_conflict_do_nothing(
        index_elements=[
            "candidate_id",
            "resume_hash",
            "model_name",
            "embedding_dimensions",
            "span_hash",
        ]
    )
    await db.execute(statement)
