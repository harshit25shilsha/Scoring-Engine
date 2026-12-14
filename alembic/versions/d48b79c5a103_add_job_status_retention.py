"""Track when jobs first become non-posted for delayed local cleanup.

Revision ID: d48b79c5a103
Revises: b7e4c2a1d9f0
Create Date: 2026-12-14 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d48b79c5a103"
down_revision: Union[str, Sequence[str], None] = "b7e4c2a1d9f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "job_status_retention",
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("non_posted_since", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs_raw.job_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index(
        "ix_job_status_retention_non_posted_since",
        "job_status_retention",
        ["non_posted_since"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_job_status_retention_non_posted_since",
        table_name="job_status_retention",
    )
    op.drop_table("job_status_retention")
