"""The GitLab service account's token, held by this box for one installation (GRPH-2859, P136).

One row per box-held GitLab installation: the GitLab base URL, the top-level group the
service account belongs to, the account's GitLab id and username, its token (encrypted at
rest through `security.secrets`), the token's fingerprint and the expiry GitLab reports for
it. A new table, so nothing to backfill.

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


def downgrade() -> None:
    op.drop_table("gitlab_service_accounts")
