from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database.base import Base


class ResumeSpanEmbedding(Base):
    __tablename__ = "resume_span_embeddings"

    candidate_id: Mapped[int] = mapped_column(
        ForeignKey("resume_processed.candidate_id", ondelete="CASCADE"),
        primary_key=True,
    )
    resume_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_name: Mapped[str] = mapped_column(String(200), primary_key=True)
    embedding_dimensions: Mapped[int] = mapped_column(Integer, primary_key=True)
    span_hash: Mapped[str] = mapped_column(String(64), primary_key=True)

    span_text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(
        Vector(settings.EMBEDDINGS_DIMENSIONS)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
