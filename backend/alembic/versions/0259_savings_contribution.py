"""Cross-install tier-routing savings contribution (GRPH-2304, GRPH-P117).

`platform_savings_cells` is the hosted accept of a box's weekly savings rollup;
`sync_link.last_savings_rows` is what the box last sent, for the sync page.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0259"
down_revision: Union[str, None] = "0258"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "platform_savings_cells",
        sa.Column("instance_id", sa.String(), primary_key=True),
        sa.Column("week", sa.String(8), primary_key=True),
        sa.Column("scorer_hash", sa.String(64), primary_key=True),
        sa.Column("cheap_model", sa.String(128), primary_key=True),
        sa.Column("cheap_binary_version", sa.String(32), primary_key=True),
        sa.Column("frontier_model", sa.String(128), primary_key=True),
        sa.Column("frontier_binary_version", sa.String(32), primary_key=True),
        sa.Column("routed_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("routed_signed_off", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("routed_wall_seconds", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("routed_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("holdout_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("holdout_signed_off", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("holdout_wall_seconds", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("holdout_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("sync_link", sa.Column("last_savings_rows", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("sync_link", "last_savings_rows")
    op.drop_table("platform_savings_cells")
