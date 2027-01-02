"""CI timings: one row per finished CI job on an item's pull request (GRPH-2979, P146).

`flow_ci_jobs` holds when each job asked for a runner, when a runner took it and when it
finished, read from the CI poll the box already makes. A missing time is NULL, which reads as
not measured. A new table, so nothing to backfill.

Revision ID: 0314
Revises: 0313
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0314"
down_revision: Union[str, None] = "0313"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "flow_ci_jobs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("item_id", sa.String(), sa.ForeignKey("items.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("head_commit", sa.String(), nullable=False),
        sa.Column("run_key", sa.String(), nullable=False),
        sa.Column("job_key", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("conclusion", sa.String(), nullable=False),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("item_id", "head_commit", "job_key",
                            name="uq_flow_ci_jobs_item_commit_job"),
    )
    op.create_index("ix_flow_ci_jobs_project_id", "flow_ci_jobs", ["project_id"])
    op.create_index("ix_flow_ci_jobs_item_id", "flow_ci_jobs", ["item_id"])
    op.create_index("ix_flow_ci_jobs_completed_at", "flow_ci_jobs", ["completed_at"])


def downgrade() -> None:
    op.drop_index("ix_flow_ci_jobs_completed_at", table_name="flow_ci_jobs")
    op.drop_index("ix_flow_ci_jobs_item_id", table_name="flow_ci_jobs")
    op.drop_index("ix_flow_ci_jobs_project_id", table_name="flow_ci_jobs")
    op.drop_table("flow_ci_jobs")
