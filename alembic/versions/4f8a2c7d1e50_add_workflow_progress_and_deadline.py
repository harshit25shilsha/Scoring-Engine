"""add workflow progress and deadline

Revision ID: 4f8a2c7d1e50
Revises: d2e4f8a1b7c3
Create Date: 2026-12-23 16:15:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "4f8a2c7d1e50"
down_revision: Union[str, Sequence[str], None] = "d2e4f8a1b7c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "workflow_runs",
        sa.Column("current_stage", sa.String(length=80), nullable=True),
    )
    op.add_column(
        "workflow_runs",
        sa.Column(
            "processed_count",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "workflow_runs",
        sa.Column("total_count", sa.Integer(), nullable=True),
    )
    op.add_column(
        "workflow_runs",
        sa.Column(
            "progress_updated_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.add_column(
        "workflow_runs",
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_workflow_runs_processed_count",
        "workflow_runs",
        "processed_count >= 0",
    )
    op.create_check_constraint(
        "ck_workflow_runs_total_count",
        "workflow_runs",
        "total_count IS NULL OR total_count >= 0",
    )
    op.create_check_constraint(
        "ck_workflow_runs_progress_bounds",
        "workflow_runs",
        "total_count IS NULL OR processed_count <= total_count",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_workflow_runs_progress_bounds",
        "workflow_runs",
        type_="check",
    )
    op.drop_constraint(
        "ck_workflow_runs_total_count",
        "workflow_runs",
        type_="check",
    )
    op.drop_constraint(
        "ck_workflow_runs_processed_count",
        "workflow_runs",
        type_="check",
    )
    op.drop_column("workflow_runs", "deadline_at")
    op.drop_column("workflow_runs", "progress_updated_at")
    op.drop_column("workflow_runs", "total_count")
    op.drop_column("workflow_runs", "processed_count")
    op.drop_column("workflow_runs", "current_stage")
