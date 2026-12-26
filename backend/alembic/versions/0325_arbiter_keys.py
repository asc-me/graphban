"""arbiter_keys: an API key bound to one seat and one decision question (GRPH-3109).

Two nullable columns on `api_keys`. Both NULL is every key minted before this change, and
such a key behaves exactly as it did. No backfill.

Revision ID: 0325
Revises: 0324
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0325"
down_revision: Union[str, None] = "0324"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("arbiter_seat_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("arbiter_question_id", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("arbiter_question_id")
        batch.drop_column("arbiter_seat_id")
