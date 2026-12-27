"""arbiter_standards: the arbiter may look up industry standards (GRPH-3200, P153).

`projects.arbiter_standards` is the per-project switch, off by default: on, the
`ruling-wanted` watcher grants the default arbiter child WebSearch. `rulings.standards` is the
list of `{title, url, applies}` the child's search found, and `rulings.standards_searched`
whether it searched at all. Existing rows read as not searched, with no standards. No backfill.

Revision ID: 0336
Revises: 0335
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0336"
down_revision: Union[str, None] = "0335"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("arbiter_standards", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))
    with op.batch_alter_table("rulings") as batch:
        batch.add_column(sa.Column("standards", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("standards_searched", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("rulings") as batch:
        batch.drop_column("standards_searched")
        batch.drop_column("standards")
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("arbiter_standards")
