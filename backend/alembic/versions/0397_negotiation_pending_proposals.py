"""Contract texts sent out of turn (GRPH-3674, P174).

Adds `contract_negotiations.pending_proposals`: texts a side sent while it was the other
side's turn, kept and used at the start of the sender's next turn. Reversible.

Revision ID: 0397
Revises: 0396
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0397"
down_revision: Union[str, None] = "0396"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("contract_negotiations") as batch:
        batch.add_column(sa.Column(
            "pending_proposals", sa.JSON(), nullable=False, server_default="[]"))


def downgrade() -> None:
    with op.batch_alter_table("contract_negotiations") as batch:
        batch.drop_column("pending_proposals")
