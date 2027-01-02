"""What contract an item's work started against (GRPH-2580, GRPH-P130).

Two nullable JSON columns. Null is "this item did not start against a contract":
a later first version is not a change of something it started on. There is
nothing to backfill. `contract_at_start` maps a link id to the spec it started
against. `contract_ack` maps a link id to the hash the holder has read, or ""
when they acknowledged that the contract is gone.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0278"
down_revision: Union[str, None] = "0277"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column("contract_at_start", sa.JSON(), nullable=True))
    op.add_column("items", sa.Column("contract_ack", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("items", "contract_ack")
    op.drop_column("items", "contract_at_start")
