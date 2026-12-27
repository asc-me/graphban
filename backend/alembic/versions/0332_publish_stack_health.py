"""publish_stack_health: a per-project switch for sending scan health (GRPH-P155 S2).

On by default, including for existing projects: the server_default backfills it, like the
other publish-to-org switches (0204).

Revision ID: 0332
Revises: 0331
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0332"
down_revision: Union[str, None] = "0331"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("publish_stack_health", sa.Boolean(), nullable=False,
                                        server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("projects", "publish_stack_health")
