"""The GitLab service account's token, held by this box for one installation (GRPH-2859, P136).

One row per box-held GitLab installation: the GitLab base URL, the top-level group the
service account belongs to, the account's GitLab id and username, its token (encrypted at
rest through `security.secrets`), the token's fingerprint and the expiry GitLab reports for
it.

`gitlab_minted_tokens` is one row per project access token this box handed out and has not
yet seen revoked: GitLab's id for the token (never the token), the project it is on, when
the handed-out hour ends (`revoke_at`) and when GitLab would stop it on its own. The holder
revokes at GitLab from these rows.

Two new tables, so nothing to backfill.

Revision ID: 0316
Revises: 0315
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0316"
down_revision: Union[str, None] = "0315"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "gitlab_service_accounts",
        sa.Column("installation_id", sa.String(),
                  sa.ForeignKey("installations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("base_url", sa.String(), nullable=False),
        sa.Column("group_path", sa.String(), nullable=False),
        sa.Column("account_id", sa.String(), nullable=False),
        sa.Column("account_username", sa.String(), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("token_fingerprint", sa.String(), nullable=False),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "gitlab_minted_tokens",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("installation_id", sa.String(),
                  sa.ForeignKey("installations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("base_url", sa.String(), nullable=False),
        sa.Column("project_path", sa.String(), nullable=False),
        sa.Column("gitlab_token_id", sa.String(), nullable=False),
        sa.Column("minted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoke_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("gitlab_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(), nullable=False, server_default=""),
    )
    op.create_index("ix_gitlab_minted_tokens_installation_id", "gitlab_minted_tokens",
                    ["installation_id"])
    op.create_index("ix_gitlab_minted_tokens_revoke_at", "gitlab_minted_tokens", ["revoke_at"])


def downgrade() -> None:
    op.drop_index("ix_gitlab_minted_tokens_revoke_at", table_name="gitlab_minted_tokens")
    op.drop_index("ix_gitlab_minted_tokens_installation_id", table_name="gitlab_minted_tokens")
    op.drop_table("gitlab_minted_tokens")
    op.drop_table("gitlab_service_accounts")
