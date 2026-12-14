"""`design_corrections.cited_path` / `cited_hash`: the code a correction quotes (GRPH-2407,
landing GRPH-1308).

Revision ID: 0265
Revises: 0264
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0265"
down_revision: Union[str, None] = "0264"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("design_corrections") as batch:
        batch.add_column(sa.Column("cited_path", sa.String(), nullable=False, server_default=""))
        batch.add_column(sa.Column("cited_hash", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("design_corrections") as batch:
        batch.drop_column("cited_hash")
        batch.drop_column("cited_path")
