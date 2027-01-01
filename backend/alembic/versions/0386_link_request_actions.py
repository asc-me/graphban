"""Link requests carry a contract choice and what the other owner turned off (GRPH-3667).

Adds `project_links.agree_contract` (default on) and `turned_off_forward` /
`turned_off_back`, the actions the other owner trimmed when answering a request.
Existing rows take the defaults. Reversible.

Revision ID: 0386
Revises: 0385
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0386"
down_revision: Union[str, None] = "0385"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("project_links", sa.Column(
        "agree_contract", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("project_links", sa.Column(
        "turned_off_forward", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("project_links", sa.Column(
        "turned_off_back", sa.JSON(), nullable=False, server_default="[]"))


def downgrade() -> None:
    op.drop_column("project_links", "turned_off_back")
    op.drop_column("project_links", "turned_off_forward")
    op.drop_column("project_links", "agree_contract")
