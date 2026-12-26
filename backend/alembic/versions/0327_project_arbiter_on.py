"""project_arbiter_on: the project's arbiter switch (GRPH-3110, P153 "Starting the arbiter").

One boolean on `projects`, off for every existing project and every new one. Only a signed-in
project owner or admin turns it on. No backfill.

Revision ID: 0327
Revises: 0326
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0327"
down_revision: Union[str, None] = "0326"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("arbiter_on", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("arbiter_on")
