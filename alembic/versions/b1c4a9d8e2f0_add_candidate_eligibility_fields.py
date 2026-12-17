"""Add source eligibility fields to candidate_raw.

Revision ID: b1c4a9d8e2f0
Revises: a6c91b4e2f73
Create Date: 2026-12-17 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b1c4a9d8e2f0"
down_revision: Union[str, Sequence[str], None] = "a6c91b4e2f73"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Nullable preserves the distinction between a source value explicitly
    # supplied as false/incomplete and an unknown legacy/source value.
    op.add_column(
        "candidate_raw",
        sa.Column("available_for_work", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "candidate_raw",
        sa.Column("profile_completeness", sa.String(length=50), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("candidate_raw", "profile_completeness")
    op.drop_column("candidate_raw", "available_for_work")
