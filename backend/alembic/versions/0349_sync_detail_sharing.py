"""sync_project.share_details: may this box share hosts and recommendations (GRPH-3438).

Off for every existing row. Reversible.

Revision ID: 0349
Revises: 0348
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0349"
down_revision: Union[str, None] = "0348"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("sync_project") as batch:
        batch.add_column(sa.Column(
            "share_details", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("sync_project") as batch:
        batch.drop_column("share_details")
