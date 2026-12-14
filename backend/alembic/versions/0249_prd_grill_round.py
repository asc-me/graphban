"""PRD grill round (GRPH-2184).

- `prds.grill_round`: the questions the latest `grill_prd` round asked and the transcript
  seq it asked them at, so a grill cannot complete while one of them has no answer.
  NULL means no `grill_prd` round has been asked — no hold, exactly as before.
  Data effect: none on existing rows.

Revision ID: 0249
Revises: 0248
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0249"
down_revision: Union[str, None] = "0248"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("prds", sa.Column("grill_round", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("prds") as batch:
        batch.drop_column("grill_round")
