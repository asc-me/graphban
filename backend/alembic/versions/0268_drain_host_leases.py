"""Hosts attached to a drain and the clusters each leases (GRPH-2411, P122 "Outposts").

Several outposts serve one drain. Each declares its capacity and adapters every cycle
(`drain_hosts`, one row per drain and host) and leases clusters from the server
(`drain_leases`, one row per leased item). `drain_leases.item_id` is UNIQUE: no item is
ever leased to two hosts, whatever two hosts ask at once. `drains.lease_seconds` lets a
drain override the window a lease lasts without renewal (NULL: the presence timeout).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0268"
down_revision: Union[str, None] = "0267"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("drains", sa.Column("lease_seconds", sa.Integer(), nullable=True))
    op.create_table(
        "drain_leases",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("drain_id", sa.String(), sa.ForeignKey("drains.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("item_id", sa.String(), nullable=False, unique=True),
        sa.Column("item_key", sa.String(), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("host", sa.String(), nullable=False, server_default=""),
        sa.Column("branch", sa.String(), nullable=True),
        sa.Column("head", sa.String(), nullable=True),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_drain_leases_drain_id", "drain_leases", ["drain_id"])
    op.create_index("ix_drain_leases_agent_id", "drain_leases", ["agent_id"])
    op.create_table(
        "drain_hosts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("drain_id", sa.String(), sa.ForeignKey("drains.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("host", sa.String(), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("capacity", sa.Integer(), nullable=True),
        sa.Column("adapters", sa.JSON(), nullable=True),
        sa.Column("seats", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("drain_id", "host", name="uq_drain_host"),
    )
    op.create_index("ix_drain_hosts_drain_id", "drain_hosts", ["drain_id"])


def downgrade() -> None:
    op.drop_index("ix_drain_hosts_drain_id", table_name="drain_hosts")
    op.drop_table("drain_hosts")
    op.drop_index("ix_drain_leases_agent_id", table_name="drain_leases")
    op.drop_index("ix_drain_leases_drain_id", table_name="drain_leases")
    op.drop_table("drain_leases")
    op.drop_column("drains", "lease_seconds")
