"""Record the commit range a Stack part or connection first appeared in (GRPH-3732, P176).

Adds `stack_first_seen`. Reversible.

Revision ID: 0391
Revises: 0390
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0391"
down_revision: Union[str, None] = "0390"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "stack_first_seen",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("key", sa.String(400), nullable=False),
        sa.Column("from_sha", sa.String(), nullable=False),
        sa.Column("to_sha", sa.String(), nullable=False),
        sa.Column("from_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("to_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.UniqueConstraint("project_id", "kind", "key", name="uq_stack_first_seen"),
    )
    op.create_index("ix_stack_first_seen_project_id", "stack_first_seen", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_stack_first_seen_project_id", table_name="stack_first_seen")
    op.drop_table("stack_first_seen")
