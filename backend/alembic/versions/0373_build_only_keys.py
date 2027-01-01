"""build_only_keys: an API key that may build and may not review (GRPH-3503).

One boolean on `api_keys`. False is every key minted before this change, and such a
key behaves as it did. No backfill.

Revision ID: 0373
Revises: 0372
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0373"
down_revision: Union[str, None] = "0372"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("build_only", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("build_only")
