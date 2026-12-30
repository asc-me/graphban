"""prd_specs.stack_state: a Stack map pin taken when the map could not be refreshed (GRPH-3279, P156).

"stale" marks a pin of the last snapshot; "none" records that no snapshot existed.
Empty on every existing row.

Revision ID: 0345
Revises: 0344
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0345"
down_revision: Union[str, None] = "0344"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("prd_specs", sa.Column(
        "stack_state", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("prd_specs", "stack_state")
