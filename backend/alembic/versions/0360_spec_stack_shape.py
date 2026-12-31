"""spec stack shape: the Stack map's shape stored beside a live version (GRPH-3458).

Revision ID: 0360
Revises: 0359
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0360"
down_revision: Union[str, None] = "0359"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("stack_shape", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "stack_shape")
