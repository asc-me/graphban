"""ruling_harness: the harness an arbiter recommendation was made on (GRPH-3347, P153).

`harness` is the adapter/CLI the arbiter child ran on (claude, qwen-code, codex, ...). Empty
is a recommendation made before this change, or by a child whose harness nobody recorded: it
reads as not recorded, never as a guessed one. The watcher fills it from what it launched
(`rulings.record_try`) when the child registered without capabilities. No backfill.

Revision ID: 0343
Revises: 0342
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0343"
down_revision: Union[str, None] = "0342"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("rulings") as batch:
        batch.add_column(sa.Column("harness", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("rulings") as batch:
        batch.drop_column("harness")
