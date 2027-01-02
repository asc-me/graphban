"""`projects.watcher_opt_in_on_approval` and `prds.watcher_opt_in_source`: PRDs approved from
now on start opted in to the standing watcher, unless a person set the opt-in by hand
(GRPH-2406).

Revision ID: 0266
Revises: 0265
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0266"
down_revision: Union[str, None] = "0265"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("watcher_opt_in_on_approval", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))
    with op.batch_alter_table("prds") as batch:
        batch.add_column(sa.Column("watcher_opt_in_source", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("prds") as batch:
        batch.drop_column("watcher_opt_in_source")
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("watcher_opt_in_on_approval")
