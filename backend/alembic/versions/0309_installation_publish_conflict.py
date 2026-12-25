"""Publishing an installation: a refused publish keeps the box's change (GRPH-2852, P136).

`installations.publish_conflict` is `stale_base_hash` or `unknown_parent` when the console
refused this box's last publish of the row; while it is set the box keeps its local change and
a pull does not overwrite it. `installations.publish_current_hash` is the console's version
named by that refusal (or carried by a later pull). Every existing row has no conflict.

Revision ID: 0309
Revises: 0308
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0309"
down_revision: Union[str, None] = "0308"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("installations", sa.Column("publish_conflict", sa.String(), nullable=True))
    op.add_column("installations",
                  sa.Column("publish_current_hash", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("installations", "publish_current_hash")
    op.drop_column("installations", "publish_conflict")
