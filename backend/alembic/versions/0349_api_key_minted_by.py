"""api_keys.minted_by_key_id: a key that ends with the key that asked for it.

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
    op.add_column("api_keys", sa.Column("minted_by_key_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("api_keys", "minted_by_key_id")
