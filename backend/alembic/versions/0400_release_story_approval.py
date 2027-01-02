"""Approval of a release story draft (GRPH-3762, P177).

Adds the approved page, who approved it and when, and when the page went out, to
`release_story_drafts`. Reversible.

Revision ID: 0400
Revises: 0399
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0400"
down_revision: Union[str, None] = "0399"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("release_story_drafts") as b:
        b.add_column(sa.Column("approved_cards", sa.JSON(), nullable=True))
        b.add_column(sa.Column("approved_by", sa.String(), nullable=False, server_default=""))
        b.add_column(sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("release_story_drafts") as b:
        b.drop_column("published_at")
        b.drop_column("approved_at")
        b.drop_column("approved_by")
        b.drop_column("approved_cards")
