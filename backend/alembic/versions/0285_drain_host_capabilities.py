"""Host capabilities on a drain declaration (GRPH-2598).

What a host measured this cycle: usable adapter names plus `gh` and/or `push`.
NULL is a row from before this column, or a declaration that omitted the field.
That is not a capability list — the merger lease reads it as lacking `gh`.
No backfill: an unread capability is not "has gh".

Renumbered from 0284 after GRPH-2624 took that revision for the box release
channel. Earlier numbers were taken the same way: 0282 is reservation waits
(GRPH-2612) and 0283 is host scopes (GRPH-2594).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0285"
down_revision: Union[str, None] = "0284"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.add_column(sa.Column("capabilities", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.drop_column("capabilities")
