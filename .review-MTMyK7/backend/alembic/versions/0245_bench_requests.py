"""Bench requests: a person asks the line's drain to benchmark harnesses (GRPH-2089).

Revision ID: 0245
Revises: 0244
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0245"
down_revision: Union[str, None] = "0244"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bench_requests",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("requested_by", sa.String(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("suite", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("claimed_by", sa.String(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pairs", sa.JSON(), nullable=True),
        sa.Column("failure", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_bench_requests_project_id", "bench_requests", ["project_id"])
    op.create_index("ix_bench_requests_status", "bench_requests", ["status"])


def downgrade() -> None:
    op.drop_index("ix_bench_requests_status", table_name="bench_requests")
    op.drop_index("ix_bench_requests_project_id", table_name="bench_requests")
    op.drop_table("bench_requests")
