"""Host capabilities on a drain declaration (GRPH-2598).

What a host measured this cycle: usable adapter names plus `gh` and/or `push`.
NULL is a row from before this column, or a declaration that omitted the field.
That is not a capability list — the merger lease reads it as lacking `gh`.
No backfill: an unread capability is not "has gh".
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0277"
down_revision: Union[str, None] = "0276"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("drain_hosts", sa.Column("capabilities", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("drain_hosts", "capabilities")
