"""arbiter starts: one open start per question version (GRPH-3425, P163).

Revision ID: 0352
Revises: 0351
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0352"
down_revision: Union[str, None] = "0351"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "arbiter_starts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("question_id", sa.String(), sa.ForeignKey("items.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("question_version", sa.String(), nullable=False),
        sa.Column("seat_id", sa.String(), nullable=False),
        sa.Column("machine", sa.String(), nullable=False, server_default=""),
        sa.Column("model", sa.String(), nullable=False, server_default=""),
        sa.Column("harness", sa.String(), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ending", sa.String(), nullable=True),
        sa.Column("open_slot", sa.String(), nullable=True),
    )
    op.create_index("ix_arbiter_starts_project_id", "arbiter_starts", ["project_id"])
    op.create_index("ix_arbiter_starts_question_id", "arbiter_starts", ["question_id"])
    op.create_index("ix_arbiter_starts_open_slot", "arbiter_starts", ["open_slot"], unique=True)


def downgrade() -> None:
    op.drop_table("arbiter_starts")
