"""project_no_ci: a project can say its repository has no CI (GRPH-3052).

One nullable JSON column on `projects`: `{test_command, set_by, set_at, reason}`. NULL is a
repository with CI, which is every project before this change, so `suite_green` stays
required exactly as it was. No backfill.

Revision ID: 0322
Revises: 0321
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0322"
down_revision: Union[str, None] = "0321"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("no_ci", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("no_ci")
