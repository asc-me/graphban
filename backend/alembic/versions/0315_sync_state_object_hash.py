"""sync_state.object_hash: the store object's hash recorded at the last sync (GRPH-3017, P142).

A sync run reads a body only for an object whose hash differs from this one. Existing rows get
the empty string, which matches no hash, so their first run after this reads each body once and
records it.

Revision ID: 0315
Revises: 0314
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0315"
down_revision: Union[str, None] = "0314"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sync_state", sa.Column("object_hash", sa.String(), nullable=False,
                                          server_default=""))


def downgrade() -> None:
    op.drop_column("sync_state", "object_hash")
