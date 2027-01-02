"""A person's answer on a possible cause of a spec gap (GRPH-3736, P176).

Adds `spec_cause_decisions`. Reversible.

Revision ID: 0394
Revises: 0393
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0394"
down_revision: Union[str, None] = "0393"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spec_cause_decisions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("key", sa.String(400), nullable=False),
        sa.Column("cause", sa.String(40), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("trail_hash", sa.String(64), nullable=False),
        sa.Column("decided_by", sa.String(), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("filed_item_id", sa.String(), nullable=True),
        sa.Column("reported_request_id", sa.String(), nullable=True),
        sa.UniqueConstraint("project_id", "kind", "key", name="uq_spec_cause_decision"),
    )
    op.create_index("ix_spec_cause_decisions_project_id", "spec_cause_decisions", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_spec_cause_decisions_project_id", table_name="spec_cause_decisions")
    op.drop_table("spec_cause_decisions")
