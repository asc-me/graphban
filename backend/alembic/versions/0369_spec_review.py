"""spec review: a person's "still correct" on a live version (GRPH-3459).

Revision ID: 0367
Revises: 0368
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0369"
down_revision: Union[str, None] = "0368"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("reviewed_by", sa.String(), nullable=False,
                                         server_default=""))
    op.add_column("documents", sa.Column("reviewed_at", sa.DateTime(timezone=True),
                                         nullable=True))
    op.add_column("documents", sa.Column("reviewed_commit", sa.String(), nullable=False,
                                         server_default=""))


def downgrade() -> None:
    op.drop_column("documents", "reviewed_commit")
    op.drop_column("documents", "reviewed_at")
    op.drop_column("documents", "reviewed_by")
