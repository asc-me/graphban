"""items.bounced_by: who sent an item back the last time (GRPH-3544).

Nullable and not backfilled: an older bounce recorded no reviewer. Reversible.

Revision ID: 0364
Revises: 0364
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0365"
down_revision: Union[str, None] = "0364"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("items") as batch:
        batch.add_column(sa.Column("bounced_by", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("items") as batch:
        batch.drop_column("bounced_by")
