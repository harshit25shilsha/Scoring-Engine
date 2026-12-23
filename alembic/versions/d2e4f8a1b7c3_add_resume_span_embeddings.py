"""add resume span embeddings

Revision ID: d2e4f8a1b7c3
Revises: e49f12b7a3d6
Create Date: 2026-12-23 15:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector


revision: str = "d2e4f8a1b7c3"
down_revision: Union[str, Sequence[str], None] = "e49f12b7a3d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "resume_span_embeddings",
        sa.Column("candidate_id", sa.Integer(), nullable=False),
        sa.Column("resume_hash", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=200), nullable=False),
        sa.Column("embedding_dimensions", sa.Integer(), nullable=False),
        sa.Column("span_hash", sa.String(length=64), nullable=False),
        sa.Column("span_text", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(dim=384), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"],
            ["resume_processed.candidate_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "candidate_id",
            "resume_hash",
            "model_name",
            "embedding_dimensions",
            "span_hash",
        ),
    )


def downgrade() -> None:
    op.drop_table("resume_span_embeddings")
