"""The arbiter's recommendation record (GRPH-3107, GRPH-P153 "Recommendation record").

One row per (decision wait, question version). A new table with no backfill: no row exists
before this, and a wait with none reads as "no recommendation", which is what it is.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0324"
down_revision: Union[str, None] = "0323"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "rulings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("item_id", sa.String(), sa.ForeignKey("items.id"), nullable=False),
        sa.Column("question_version", sa.String(length=64), nullable=False),
        sa.Column("question", sa.Text(), nullable=False, server_default=""),
        sa.Column("options", sa.JSON(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("option", sa.Text(), nullable=False, server_default=""),
        sa.Column("text", sa.Text(), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("would_change", sa.Text(), nullable=False, server_default=""),
        sa.Column("sources", sa.JSON(), nullable=True),
        sa.Column("nothing_recorded", sa.Text(), nullable=False, server_default=""),
        sa.Column("agent_id", sa.String(), nullable=False, server_default=""),
        sa.Column("model", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("item_id", "question_version", name="uq_ruling_item_version"),
    )
    op.create_index("ix_rulings_project_id", "rulings", ["project_id"])
    op.create_index("ix_rulings_item_id", "rulings", ["item_id"])


def downgrade() -> None:
    op.drop_index("ix_rulings_item_id", table_name="rulings")
    op.drop_index("ix_rulings_project_id", table_name="rulings")
    op.drop_table("rulings")
