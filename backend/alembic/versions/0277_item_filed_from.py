"""Where an item filed through a project link came from (GRPH-2577, GRPH-P130).

Four nullable columns. There is nothing to backfill: an item that was not filed
through a link leaves them null, and that null is the true negative. A filed item
names the linking project, the agent (null when the call had none), the key, and
the item in the linking project that waits on it (null when none was named).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0277"
down_revision: Union[str, None] = "0276"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column("filed_from_project_id", sa.String(), nullable=True))
    op.add_column("items", sa.Column("filed_by_agent_id", sa.String(), nullable=True))
    op.add_column("items", sa.Column("filed_by_key_id", sa.String(), nullable=True))
    op.add_column("items", sa.Column("filed_waiting_item_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("items", "filed_waiting_item_id")
    op.drop_column("items", "filed_by_key_id")
    op.drop_column("items", "filed_by_agent_id")
    op.drop_column("items", "filed_from_project_id")
