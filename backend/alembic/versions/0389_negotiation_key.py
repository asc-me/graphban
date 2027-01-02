"""negotiation keys: the negotiation, side and round a key's one turn is bound to (GRPH-3670).

Revision ID: 0389
Revises: 0388
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0389"
down_revision: Union[str, None] = "0388"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("negotiation_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("negotiation_side", sa.String(), nullable=True))
        batch.add_column(sa.Column("negotiation_round", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("negotiation_round")
        batch.drop_column("negotiation_side")
        batch.drop_column("negotiation_id")
