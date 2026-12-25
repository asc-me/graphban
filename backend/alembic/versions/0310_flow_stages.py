"""The stage record: one row per stage an item passes through (GRPH-2976, P146).

A row is opened when an item enters a stage (ready, starting, building, waiting for review,
reviewing, waiting for rework, blocked, waiting to merge) and closed when it leaves, so an
item's stage times add up to its total. `derived` marks rows the backfill rebuilt from the
event log rather than rows the recorder wrote live. A new table, so nothing to backfill here:
the backfill is a service call (`flow_stages.backfill`).

Revision ID: 0310
Revises: 0309
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0310"
down_revision: Union[str, None] = "0309"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "flow_stages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("item_id", sa.String(), sa.ForeignKey("items.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("derived", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_flow_stages_project_id", "flow_stages", ["project_id"])
    op.create_index("ix_flow_stages_item_id", "flow_stages", ["item_id"])
    op.create_index("ix_flow_stages_started_at", "flow_stages", ["started_at"])


def downgrade() -> None:
    op.drop_index("ix_flow_stages_started_at", table_name="flow_stages")
    op.drop_index("ix_flow_stages_item_id", table_name="flow_stages")
    op.drop_index("ix_flow_stages_project_id", table_name="flow_stages")
    op.drop_table("flow_stages")
