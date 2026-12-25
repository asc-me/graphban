"""review_seat_keys: an API key bound to one review-only seat and one item (GRPH-3087).

Two nullable columns on `api_keys`. Both NULL is every key minted before this change, and
such a key behaves exactly as it did. No backfill.

Revision ID: 0320
Revises: 0319
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0320"
down_revision: Union[str, None] = "0319"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("review_seat_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("review_item_id", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("review_item_id")
        batch.drop_column("review_seat_id")
