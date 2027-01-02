"""Backport progress on an item (GRPH-2622).

Nullable JSON. Null means the item is not a backport: nothing to backfill, and
an empty column is not "on stable". The tag `backport: stable` is the request;
this column is how far the cherry-pick onto `stable` has got.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0291"
down_revision: Union[str, None] = "0290"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column("backport", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("items", "backport")
