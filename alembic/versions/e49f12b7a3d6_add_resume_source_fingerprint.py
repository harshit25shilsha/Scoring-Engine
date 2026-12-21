"""Track S3 resume object metadata used by periodic reconciliation.

Revision ID: e49f12b7a3d6
Revises: c5d7e1a2b934
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e49f12b7a3d6"
down_revision: Union[str, Sequence[str], None] = "c5d7e1a2b934"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "resume_processed",
        sa.Column("resume_source_fingerprint", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("resume_processed", "resume_source_fingerprint")
