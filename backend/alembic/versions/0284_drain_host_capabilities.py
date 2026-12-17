"""Host capabilities on a drain declaration (GRPH-2598).

What a host measured this cycle: usable adapter names plus `gh` and/or `push`.
NULL is a row from before this column, or a declaration that omitted the field.
That is not a capability list — the merger lease reads it as lacking `gh`.
No backfill: an unread capability is not "has gh".

Renumbered from 0282 after GRPH-2612 took that revision for reservation waits
and GRPH-2594 took 0283 for host scopes.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0284"
down_revision: Union[str, None] = "0283"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.add_column(sa.Column("capabilities", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.drop_column("capabilities")
