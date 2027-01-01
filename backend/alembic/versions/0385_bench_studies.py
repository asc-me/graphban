"""Outside studies (GRPH-3695, P175).

Adds `bench_studies`: a study somebody else ran, kept apart from the scores. Nothing reads it
into a grid rate or a baseline. Reversible.

Revision ID: 0385
Revises: 0384
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0385"
down_revision: Union[str, None] = "0384"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bench_studies",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("vendor", sa.String(32), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("harness", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("studied_on", sa.String(10), nullable=False),
        sa.Column("run_by", sa.String(128), nullable=False),
        sa.Column("url", sa.String(512), nullable=False),
        sa.Column("runs_per_job", sa.Integer(), nullable=False),
        sa.Column("other_model_ran_same", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("findings", sa.JSON(), nullable=True),
        sa.Column("replaced_by_run_id", sa.String(), sa.ForeignKey("bench_runs.id"),
                  nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_bench_studies_project_id", "bench_studies", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_bench_studies_project_id", table_name="bench_studies")
    op.drop_table("bench_studies")
