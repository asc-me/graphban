"""Agent step timings: setup and test seconds on the attempt record (GRPH-2981, P146).

Two nullable columns. NULL is not measured (an older `gbfleet`, or an agent it did not
start), so there is nothing to backfill.

Revision ID: 0315
Revises: 0314
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0315"
down_revision: Union[str, None] = "0314"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("attempt_telemetry", sa.Column("setup_seconds", sa.Float(), nullable=True))
    op.add_column("attempt_telemetry", sa.Column("test_seconds", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("attempt_telemetry", "test_seconds")
    op.drop_column("attempt_telemetry", "setup_seconds")
