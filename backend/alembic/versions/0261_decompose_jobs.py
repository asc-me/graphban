"""decompose_prd jobs every worker can see (GRPH-2377).

A decompose that outlives its request answers `pending` with a job. The job was process
memory, and the API runs several worker processes on Postgres: a resend reached another
worker, found nothing and started a second decompose, and the poll answered 404 from every
worker but one. `decompose_jobs` holds the job; the unique `live_key` is the claim.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0261"
down_revision: Union[str, None] = "0260"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "decompose_jobs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("live_key", sa.String(), nullable=True, unique=True),
        sa.Column("prd_id", sa.String(), nullable=False),
        sa.Column("creates", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("error", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_decompose_jobs_prd_id", "decompose_jobs", ["prd_id"])


def downgrade() -> None:
    op.drop_index("ix_decompose_jobs_prd_id", table_name="decompose_jobs")
    op.drop_table("decompose_jobs")
