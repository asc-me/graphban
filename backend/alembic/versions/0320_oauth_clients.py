"""oauth_clients, oauth_connections, oauth_tokens; mcp_signin.metadata_documents
(GRPH-3069, P148 Client registration).

`oauth_clients` holds the MCP clients that may ask a person to sign in: Client ID Metadata
Documents (fetched and cached) and dynamically registered clients. `oauth_connections` and
`oauth_tokens` are the tables the Approval and Tokens sections fill. `metadata_documents` on
the one `mcp_signin` row lets an admin turn metadata documents off; it starts on, which is
what a box with no row already means. No backfill.

Revision ID: 0320
Revises: 0319
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0320"
down_revision: Union[str, None] = "0319"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("mcp_signin", sa.Column("metadata_documents", sa.Boolean(), nullable=False,
                                          server_default=sa.true()))
    op.create_table(
        "oauth_clients",
        sa.Column("client_id", sa.String(length=512), primary_key=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("client_name", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("client_uri", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("redirect_uris", sa.JSON(), nullable=False),
        sa.Column("registered_from", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("created_at", _TZ, nullable=False),
        sa.Column("fetched_at", _TZ, nullable=True),
        sa.Column("expires_at", _TZ, nullable=True),
        sa.Column("approved_at", _TZ, nullable=True),
    )
    op.create_table(
        "oauth_connections",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("client_id", sa.String(length=512),
                  sa.ForeignKey("oauth_clients.client_id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("scope", sa.String(length=100), nullable=False, server_default="mcp:read"),
        sa.Column("created_at", _TZ, nullable=False),
        sa.Column("last_used_at", _TZ, nullable=True),
        sa.Column("revoked_at", _TZ, nullable=True),
    )
    op.create_index("ix_oauth_connections_client_id", "oauth_connections", ["client_id"])
    op.create_index("ix_oauth_connections_user_id", "oauth_connections", ["user_id"])
    op.create_index("ix_oauth_connections_project_id", "oauth_connections", ["project_id"])
    op.create_table(
        "oauth_tokens",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("connection_id", sa.String(length=40),
                  sa.ForeignKey("oauth_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("redirect_uri", sa.String(length=1000), nullable=False, server_default=""),
        sa.Column("code_challenge", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("created_at", _TZ, nullable=False),
        sa.Column("expires_at", _TZ, nullable=False),
        sa.Column("used_at", _TZ, nullable=True),
        sa.Column("revoked_at", _TZ, nullable=True),
    )
    op.create_index("ix_oauth_tokens_connection_id", "oauth_tokens", ["connection_id"])


def downgrade() -> None:
    op.drop_index("ix_oauth_tokens_connection_id", table_name="oauth_tokens")
    op.drop_table("oauth_tokens")
    for col in ("project_id", "user_id", "client_id"):
        op.drop_index(f"ix_oauth_connections_{col}", table_name="oauth_connections")
    op.drop_table("oauth_connections")
    op.drop_table("oauth_clients")
    op.drop_column("mcp_signin", "metadata_documents")
