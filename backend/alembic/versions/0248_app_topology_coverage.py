"""App topology coverage (GRPH-2171).

- `app_topologies.coverage`: what the producer read, what produced nothing, and the
  recognised files it did not read, as posted. NULL on rows posted before this column
  and on posts from a producer that sends none — "not reported", never "complete".
  Data effect: none on existing rows.

Revision ID: 0248
Revises: 0247
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0248"
down_revision: Union[str, None] = "0247"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("app_topologies", sa.Column("coverage", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("app_topologies") as batch:
        batch.drop_column("coverage")
