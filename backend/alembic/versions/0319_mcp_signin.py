"""mcp_signin: the one address MCP clients sign in at (GRPH-3068, P148 Discovery).

One row under the fixed id `box`, like `tls_custom`. `address` is the https origin an admin
chose in Settings, HTTPS; empty means the HTTPS address the box reports. No backfill: a box
with no row uses the reported address, which is the starting value the PRD asks for.

Revision ID: 0319
Revises: 0318
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0319"
down_revision: Union[str, None] = "0318"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "mcp_signin",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("address", sa.String(length=300), nullable=False, server_default=""),
        sa.Column("updated_by", sa.String(), nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("mcp_signin")
