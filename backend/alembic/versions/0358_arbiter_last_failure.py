"""arbiter setting: why the last start was refused for its model (GRPH-3428, P163).

Revision ID: 0358
Revises: 0357
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0358"
down_revision: Union[str, None] = "0357"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("arbiter_settings") as batch:
        batch.add_column(sa.Column("last_failure", sa.String(), nullable=False,
                                   server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("arbiter_settings") as batch:
        batch.drop_column("last_failure")
