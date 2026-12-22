"""Add unique (candidate_id, job_id) constraint to candidate_job_scores.

Revision ID: c5d7e1a2b934
Revises: a45c81e94d23
Create Date: 2026-12-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


revision: str = "c5d7e1a2b934"
down_revision: Union[str, Sequence[str], None] = "a45c81e94d23"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Keep one row per pair: prefer a manual override, then a finalized score,
    # then the newest row. The constraint cannot be created while duplicates exist.
    op.execute("""
        DELETE FROM candidate_job_scores
        WHERE id IN (
            SELECT id FROM (
                SELECT id,
                       ROW_NUMBER() OVER (
                           PARTITION BY candidate_id, job_id
                           ORDER BY (override_score IS NOT NULL) DESC,
                                    (overall_score IS NOT NULL) DESC,
                                    id DESC
                       ) AS rn
                FROM candidate_job_scores
            ) ranked
            WHERE rn > 1
        )
    """)
    op.create_unique_constraint(
        "uq_candidate_job_scores_candidate_job",
        "candidate_job_scores",
        ["candidate_id", "job_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_candidate_job_scores_candidate_job",
        "candidate_job_scores",
        type_="unique",
    )