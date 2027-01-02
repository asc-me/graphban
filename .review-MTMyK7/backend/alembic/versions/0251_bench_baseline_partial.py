"""Partial and quick baselines (GRPH-2250).

- `bench_baselines.planned`: tasks the run planned. NULL on a record posted whole.
- `bench_baselines.quick`: set by the request. Data effect: existing rows are full (false).

Revision ID: 0251
Revises: 0250
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0251"
down_revision: Union[str, None] = "0250"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("bench_baselines", sa.Column("planned", sa.Integer(), nullable=True))
    op.add_column("bench_baselines", sa.Column(
        "quick", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("bench_baselines") as batch:
        batch.drop_column("quick")
        batch.drop_column("planned")
