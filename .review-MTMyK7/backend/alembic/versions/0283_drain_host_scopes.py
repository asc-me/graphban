"""A host may declare the scopes it seats (GRPH-2594).

`drain_hosts.scopes` is the public scope keys that host may be granted a cluster of.
NULL and an empty list both mean no seating limit: a full-record host, and every host
that declared before this column existed, seats the whole record. A joined host writes
the one scope it was installed for on each declaration, replacing the previous list.

Renumbered from 0282 after GRPH-2612 took that revision for reservation waits.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0283"
down_revision: Union[str, None] = "0282"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.add_column(sa.Column("scopes", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.drop_column("scopes")
