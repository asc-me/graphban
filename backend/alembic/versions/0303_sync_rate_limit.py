"""Count consecutive 429 answers to project-sync pushes, and store the wait (GRPH-2803).

Held on ``sync_project`` so any worker can report it, not only the one that flushes.

Revision ID: 0303
Revises: 0302
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0303"
down_revision: Union[str, None] = "0302"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("sync_project") as batch:
        batch.add_column(sa.Column("rate_limit_count", sa.Integer(), nullable=False,
                                   server_default="0"))
        batch.add_column(sa.Column("rate_limit_retry_after", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("push_held_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sync_project") as batch:
        batch.drop_column("push_held_until")
        batch.drop_column("rate_limit_retry_after")
        batch.drop_column("rate_limit_count")
