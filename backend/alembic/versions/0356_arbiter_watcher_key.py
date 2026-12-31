"""the arbiter watcher key (GRPH-3426).

Adds `api_keys.arbiter_watcher` (false for every key) and `arbiter_watcher_reports`, one row
per watcher key and machine. Reversible.

Revision ID: 0356
Revises: 0355
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0356"
down_revision: Union[str, None] = "0355"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column(
            "arbiter_watcher", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "arbiter_watcher_reports",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("key_id", sa.String(), sa.ForeignKey("api_keys.id"), nullable=False),
        sa.Column("machine", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False, server_default=""),
        sa.Column("check_every_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("key_id", "machine", name="uq_arbiter_watcher_key_machine"),
    )
    op.create_index("ix_arbiter_watcher_reports_key_id", "arbiter_watcher_reports", ["key_id"])


def downgrade() -> None:
    op.drop_index("ix_arbiter_watcher_reports_key_id", table_name="arbiter_watcher_reports")
    op.drop_table("arbiter_watcher_reports")
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("arbiter_watcher")
