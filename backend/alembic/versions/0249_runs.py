"""Runs (GRPH-2214).

- `runs`: one row per supervisor drain, opened at its first seat mint, closed by the
  drained/stalled drain alert.
- `enrolments.run_id`: the run a seat belongs to. NULL on seats minted before this.
  Data effect: none on existing rows.

Revision ID: 0249
Revises: 0248
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0249"
down_revision: Union[str, None] = "0248"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "runs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("scope_kind", sa.String(), nullable=True),
        sa.Column("scope_id", sa.String(), nullable=True),
        sa.Column("machine", sa.String(), nullable=True),
        sa.Column("minted_by", sa.String(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("exit_reason", sa.Text(), nullable=True),
    )
    op.create_index("ix_runs_project_id", "runs", ["project_id"])
    op.create_index("ix_runs_scope_id", "runs", ["scope_id"])
    op.add_column("enrolments", sa.Column("run_id", sa.String(), nullable=True))
    op.create_index("ix_enrolments_run_id", "enrolments", ["run_id"])


def downgrade() -> None:
    with op.batch_alter_table("enrolments") as batch:
        batch.drop_index("ix_enrolments_run_id")
        batch.drop_column("run_id")
    op.drop_index("ix_runs_scope_id", table_name="runs")
    op.drop_index("ix_runs_project_id", table_name="runs")
    op.drop_table("runs")
