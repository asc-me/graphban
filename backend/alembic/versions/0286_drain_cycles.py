"""Finished drain cycles, with the versions they ran and whether they stalled (GRPH-2627).

A Beta host records each finished cycle so `promote` can see that this exact cut ran
through one cycle without a stall. Existing drains gain no rows: nothing has been
recorded, which is not a clean cycle.

Renumbered from 0285 after GRPH-2598 took that revision for host capabilities.
Earlier numbers were taken the same way: 0282 is reservation waits (GRPH-2612),
0283 is host scopes (GRPH-2594), and 0284 is the box release channel (GRPH-2624).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0286"
down_revision: Union[str, None] = "0285"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "drain_cycles",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("drain_id", sa.String(), sa.ForeignKey("drains.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("host", sa.String(), nullable=False),
        sa.Column("host_id", sa.String(), nullable=True),
        sa.Column("fleet_version", sa.String(), nullable=False, server_default=""),
        sa.Column("box_version", sa.String(), nullable=False, server_default=""),
        sa.Column("cli_version", sa.String(), nullable=False, server_default=""),
        sa.Column("stalled", sa.Boolean(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False, server_default=""),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_drain_cycles_drain_id", "drain_cycles", ["drain_id"])


def downgrade() -> None:
    op.drop_index("ix_drain_cycles_drain_id", table_name="drain_cycles")
    op.drop_table("drain_cycles")
