"""Add durable workflow queue storage.

Revision ID: a6c91b4e2f73
Revises: e3a9c772b6f1
Create Date: 2026-12-16 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "a6c91b4e2f73"
down_revision: Union[str, Sequence[str], None] = "e3a9c772b6f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workflow_type", sa.String(length=80), nullable=False),
        sa.Column(
            "trigger_source",
            sa.String(length=24),
            server_default="manual",
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="queued",
            nullable=False,
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "result",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name="ck_workflow_runs_status",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_workflow_runs_attempt_count",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_workflow_runs_claim",
        "workflow_runs",
        ["status", "available_at", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_workflow_runs_lease_expiry",
        "workflow_runs",
        ["lease_expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "uq_workflow_runs_idempotency_key",
        "workflow_runs",
        ["idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_workflow_runs_scheduler_active",
        "workflow_runs",
        ["workflow_type"],
        unique=True,
        postgresql_where=sa.text(
            "trigger_source = 'scheduler' AND status IN ('queued', 'running')"
        ),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_workflow_runs_scheduler_active",
        table_name="workflow_runs",
    )
    op.drop_index(
        "uq_workflow_runs_idempotency_key",
        table_name="workflow_runs",
    )
    op.drop_index("ix_workflow_runs_lease_expiry", table_name="workflow_runs")
    op.drop_index("ix_workflow_runs_claim", table_name="workflow_runs")
    op.drop_table("workflow_runs")
