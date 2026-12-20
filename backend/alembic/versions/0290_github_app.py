"""github_app: the org's own GitHub App connected to this box (GRPH-2631, PRD-134).

One row under the fixed id `box`, like `tls_authority` and `vapid_keys`. The private key is
stored through `security.secrets.encrypt`; no API returns it. `reach` is the last measured
answer per repository, so opening the settings page spends none of the App's rate allowance.

Revision ID: 0290
Revises: 0289
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0290"
down_revision: Union[str, None] = "0289"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "github_app",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("app_id", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("slug", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("name", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("owner", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("html_url", sa.String(length=300), nullable=False, server_default=""),
        sa.Column("private_key", sa.Text(), nullable=False, server_default=""),
        sa.Column("key_fingerprint", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("key_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("manifest_state", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("manifest_org", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("manifest_started_by", sa.String(), nullable=False, server_default=""),
        sa.Column("manifest_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reach", sa.JSON(), nullable=True),
        sa.Column("reach_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reach_problem", sa.String(length=300), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("github_app")
