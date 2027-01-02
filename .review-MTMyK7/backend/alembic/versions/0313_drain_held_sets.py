"""Planner hold reasons: the ready tickets a drain held back, and why (GRPH-2935, P144).

`drain_held_sets` keeps one row per (project, drain key) — the drain's name, or the PRD id
its notice names. Each drain notice replaces the row. `held` NULL is "not reported" (a
notice from an older gbfleet), distinct from `[]`. A new table: no existing rows.

Revision ID: 0313
Revises: 0312
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0313"
down_revision: Union[str, None] = "0312"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "drain_held_sets",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("drain_key", sa.String(), nullable=False),
        sa.Column("prd_id", sa.String(), nullable=True),
        sa.Column("drain", sa.String(), nullable=False),
        sa.Column("held", sa.JSON(), nullable=True),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("project_id", "drain_key", name="uq_drain_held_key"),
    )
    op.create_index("ix_drain_held_sets_project_id", "drain_held_sets", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_drain_held_sets_project_id", table_name="drain_held_sets")
    op.drop_table("drain_held_sets")
