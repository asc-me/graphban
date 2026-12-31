"""Which tasks were past backlog when a type became required for `next` (GRPH-3485).

A new task needs a type (`kind`) before it moves to `next`. A task that was already in `next`
or later when that shipped is not refused, including when it returns to `next`. A status
alone cannot say which is which for a `blocked` task: one blocked last year and one filed
today with no type look the same. `items.kind_exempt` records it. This migration sets it on
every task that is not in `backlog` at the moment it runs, and nothing sets it afterwards, so
a task filed later is held to the rule from `blocked` as well as from `backlog`.

No task's type changes: an empty `kind` still reads as not recorded. Reversible.

Revision ID: 0364
Revises: 0363
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0364"
down_revision: Union[str, None] = "0363"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column(
        "kind_exempt", sa.Boolean(), nullable=False, server_default=sa.false()))
    items = sa.table("items", sa.column("status", sa.String()),
                     sa.column("kind_exempt", sa.Boolean()))
    op.execute(items.update().where(items.c.status != "backlog").values(kind_exempt=True))


def downgrade() -> None:
    op.drop_column("items", "kind_exempt")
