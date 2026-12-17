"""Time items waited on a reservation, stored on the drain (GRPH-2612).

Null is "not measured". A measured summary is what the hosts posted, merged when
the record is read. Nothing to backfill: a drain that has not looked has not waited.

Renumbered from 0279 after GRPH-2596 took that revision for the host id.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0282"
down_revision: Union[str, None] = "0281"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("drains", sa.Column("reservation_waits", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("drains", "reservation_waits")
