"""Whether the target repository has a ticket (GRPH-3565, P170).

Adds `items.contribution_state`: `not_sent`, `proposed`, `changes_requested`, `accepted` or
`declined`. Existing rows are `not_sent`, because nothing was sent before this column
existed. Reversible.

Revision ID: 0393
Revises: 0392
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0393"
down_revision: Union[str, None] = "0392"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "items",
        sa.Column(
            "contribution_state", sa.String(), nullable=False, server_default="not_sent"
        ),
    )


def downgrade() -> None:
    op.drop_column("items", "contribution_state")
