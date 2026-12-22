"""Allow partial as a terminal workflow status."""

from typing import Sequence, Union

from alembic import op


revision: str = "a45c81e94d23"
down_revision: Union[str, Sequence[str], None] = "b1c4a9d8e2f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint(
        "ck_workflow_runs_status",
        "workflow_runs",
        type_="check",
    )
    op.create_check_constraint(
        "ck_workflow_runs_status",
        "workflow_runs",
        "status IN ('queued', 'running', 'succeeded', 'partial', 'failed')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE workflow_runs SET status = 'succeeded' WHERE status = 'partial'"
    )
    op.drop_constraint(
        "ck_workflow_runs_status",
        "workflow_runs",
        type_="check",
    )
    op.create_check_constraint(
        "ck_workflow_runs_status",
        "workflow_runs",
        "status IN ('queued', 'running', 'succeeded', 'failed')",
    )
