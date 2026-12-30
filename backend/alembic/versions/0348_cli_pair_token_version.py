"""cli_pairs.approved_token_version: the approver's sign-in epoch at approval.

Revision ID: 0348
Revises: 0347
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0348"
down_revision: Union[str, None] = "0347"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cli_pairs", sa.Column(
        "approved_token_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("cli_pairs", "approved_token_version")
