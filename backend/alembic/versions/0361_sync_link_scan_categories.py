"""sync_link.scan_categories: what the latest box-push receipt advertised (GRPH-3407).

Revision ID: 0361
Revises: 0360
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0361"
down_revision: Union[str, None] = "0360"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sync_link", sa.Column(
        "scan_categories", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("sync_link", "scan_categories")
