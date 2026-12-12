"""The drain's merger lease (GRPH-2398, PRD GRPH-P122 "Merge and review").

A drain has one merger, even when several hosts serve it. Two nullable columns on `drains`
hold the lease: the agent that merges now and when that lease lapses. Granting it is one
conditional UPDATE (`services/drains.py:merger_lease`), so two hosts asking at once cannot
both be told they hold it. NULL is "nobody holds it", which any attached host may take.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0266"
down_revision: Union[str, None] = "0265"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("drains", sa.Column("merger_agent_id", sa.String(), nullable=True))
    op.add_column("drains", sa.Column("merger_expires_at", sa.DateTime(timezone=True),
                                      nullable=True))


def downgrade() -> None:
    op.drop_column("drains", "merger_expires_at")
    op.drop_column("drains", "merger_agent_id")
