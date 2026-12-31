"""spec approval evidence: approver and commit check on a locked version (GRPH-3457).

Revision ID: 0358
Revises: 0358
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0359"
down_revision: Union[str, None] = "0358"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = [
    sa.Column("approved_by", sa.String(), nullable=False, server_default=""),
    sa.Column("commit_check", sa.String(), nullable=False, server_default=""),
    sa.Column("commit_checked_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("commit_reason", sa.String(), nullable=False, server_default=""),
]


def upgrade() -> None:
    for c in _COLUMNS:
        op.add_column("documents", c.copy())


def downgrade() -> None:
    for c in reversed(_COLUMNS):
        op.drop_column("documents", c.name)
