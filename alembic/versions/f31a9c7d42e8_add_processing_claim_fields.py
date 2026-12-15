"""Add ownership and lease timestamps for batch processing claims.

Revision ID: f31a9c7d42e8
Revises: d48b79c5a103
Create Date: 2026-12-15 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f31a9c7d42e8"
down_revision: Union[str, Sequence[str], None] = "d48b79c5a103"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "candidate_raw",
        sa.Column("resume_processing_owner", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "candidate_raw",
        sa.Column("resume_processing_claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "jobs_raw",
        sa.Column("jd_processing_owner", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "jobs_raw",
        sa.Column("jd_processing_claimed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("jobs_raw", "jd_processing_claimed_at")
    op.drop_column("jobs_raw", "jd_processing_owner")
    op.drop_column("candidate_raw", "resume_processing_claimed_at")
    op.drop_column("candidate_raw", "resume_processing_owner")
