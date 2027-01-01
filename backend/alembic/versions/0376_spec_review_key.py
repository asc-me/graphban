"""spec-review keys: the seat and the spec a reviewer's key is bound to (GRPH-3467).

Revision ID: 0376
Revises: 0375
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0376"
down_revision: Union[str, None] = "0375"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("spec_review_seat_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("spec_review_slug", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("spec_review_slug")
        batch.drop_column("spec_review_seat_id")
