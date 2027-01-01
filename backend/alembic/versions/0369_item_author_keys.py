"""items.author_keys: the API key each author registered on (GRPH-P168).

Nullable and not backfilled: an older item recorded no key. NULL is "not recorded",
never a different key. Reversible.

Revision ID: 0369
Revises: 0368
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0369"
down_revision: Union[str, None] = "0368"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("items") as batch:
        batch.add_column(sa.Column("author_keys", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("items") as batch:
        batch.drop_column("author_keys")
