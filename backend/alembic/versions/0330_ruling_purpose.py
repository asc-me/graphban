"""ruling_purpose: the app's purpose a recommendation was made under (GRPH-3156, P153).

`preamble_version` is the version of the project's governing preamble in force when the
recommendation was recorded, 0 when the project had none. NULL is a ruling made before this
change: it says neither, and is never shown as made without a preamble. `purpose_conflict` is
the arbiter's own sentence on how its recommendation goes against that preamble, empty when it
named none. No backfill.

Revision ID: 0330
Revises: 0329
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0330"
down_revision: Union[str, None] = "0329"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("rulings") as batch:
        batch.add_column(sa.Column("preamble_version", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("purpose_conflict", sa.Text(), nullable=False,
                                   server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("rulings") as batch:
        batch.drop_column("purpose_conflict")
        batch.drop_column("preamble_version")
