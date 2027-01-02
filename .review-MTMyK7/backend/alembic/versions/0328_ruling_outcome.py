"""ruling_outcome: what the person did with a recommendation (GRPH-3111, P153 "The person's answer").

`answer_first` is chosen at random when the recommendation is recorded (one in five): the
person answers before its text is shown. `outcome` is `accepted`, `answered_differently` or
`passed_on` once the question is answered, empty before. No backfill: an existing row reads as
shown-first and unsettled.

Revision ID: 0328
Revises: 0327
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0328"
down_revision: Union[str, None] = "0327"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("rulings") as batch:
        batch.add_column(sa.Column("answer_first", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))
        batch.add_column(sa.Column("outcome", sa.String(), nullable=False, server_default=""))
        batch.add_column(sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("rulings") as batch:
        batch.drop_column("settled_at")
        batch.drop_column("outcome")
        batch.drop_column("answer_first")
