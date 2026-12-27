"""Installation tokens the box minted for drain hosts (GRPH-2632, PRD-134).

One row per grant: which host asked, on which credential, for which repository, and
when it expires. The token itself is stored through `security.secrets.encrypt` and is
returned to the asking host only. Rows are kept until expiry so revoking the host's
drain credential can revoke every outstanding token on GitHub at once (owner decision
2026-12-17); `revoked_at` is a revocation GitHub confirmed, `revoke_problem` one it
could not. Existing drains gain no rows: no token has been minted.

Revision ID: 0297
Revises: 0296
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0297"
down_revision: Union[str, None] = "0296"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "drain_tokens",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("drain_id", sa.String(), sa.ForeignKey("drains.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("api_key_id", sa.String(), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("host", sa.String(), nullable=False),
        sa.Column("host_id", sa.String(), nullable=True),
        sa.Column("repository", sa.String(), nullable=False),
        sa.Column("installation_id", sa.String(), nullable=False),
        sa.Column("token", sa.String(), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_problem", sa.String(), nullable=False, server_default=""),
    )
    op.create_index("ix_drain_tokens_drain_id", "drain_tokens", ["drain_id"])
    op.create_index("ix_drain_tokens_api_key_id", "drain_tokens", ["api_key_id"])


def downgrade() -> None:
    op.drop_index("ix_drain_tokens_api_key_id", table_name="drain_tokens")
    op.drop_index("ix_drain_tokens_drain_id", table_name="drain_tokens")
    op.drop_table("drain_tokens")
