"""Store why a delegation failed, and the bounce reason of that attempt (GRPH-2786).

`delegations.failure_class` is `work` or `delivery`. NULL on a bounce is not delivery:
`tier_for` escalates it. `bounce_reason` is copied at the outcome so a later bounce
cannot rewrite an earlier attempt's listing.

Revision ID: 0301
Revises: 0300
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0301"
down_revision: Union[str, None] = "0300"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("delegations", sa.Column("failure_class", sa.String(length=16), nullable=True))
    op.add_column("delegations", sa.Column("bounce_reason", sa.String(), nullable=False,
                                           server_default=""))


def downgrade() -> None:
    op.drop_column("delegations", "bounce_reason")
    op.drop_column("delegations", "failure_class")
