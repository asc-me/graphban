"""Soft-remove a project link (GRPH-2576, PRD GRPH-P130).

A removed link stays as a row. `removed_at` set means the link is gone, which is
not the same fact as no row: reach ignores it, and a list still returns it so a
drain can say the link is gone. There are no existing rows that need a backfill;
every column is nullable and a live link leaves them null.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0276"
down_revision: Union[str, None] = "0275"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("project_links", sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("project_links", sa.Column("removed_by_agent_id", sa.String(), nullable=True))
    op.add_column("project_links", sa.Column("removed_by_key_id", sa.String(), nullable=True))
    op.add_column("project_links", sa.Column("removed_by_user_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("project_links", "removed_by_user_id")
    op.drop_column("project_links", "removed_by_key_id")
    op.drop_column("project_links", "removed_by_agent_id")
    op.drop_column("project_links", "removed_at")
