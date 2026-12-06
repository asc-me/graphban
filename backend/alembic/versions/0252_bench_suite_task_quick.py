"""Repo-suite task rows carry `quick` (GRPH-2256, GRPH-P113 Quick sample).

- `bench_suite_tasks.quick`: the task is in the suite's fixed quick sample. Data effect:
  existing rows are not quick (false), so a quick request plans none of them until re-adopted.

Revision ID: 0252
Revises: 0251
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0252"
down_revision: Union[str, None] = "0251"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("bench_suite_tasks", sa.Column(
        "quick", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("bench_suite_tasks") as batch:
        batch.drop_column("quick")
