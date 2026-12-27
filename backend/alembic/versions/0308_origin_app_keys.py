"""The Origin App's private key, held by this box for one installation (GRPH-2864, P136).

One row per box-held Origin installation: the app id, Origin's id for the app's
installation in the customer's namespace, the Ed25519 private key (encrypted at rest
through `security.secrets`), and its fingerprint. A new table, so nothing to backfill.

Revision ID: 0308
Revises: 0307
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0308"
down_revision: Union[str, None] = "0307"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "origin_app_keys",
        sa.Column("installation_id", sa.String(),
                  sa.ForeignKey("installations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("app_id", sa.String(), nullable=False),
        sa.Column("origin_installation_id", sa.String(), nullable=False),
        sa.Column("private_key", sa.Text(), nullable=False),
        sa.Column("key_fingerprint", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("origin_app_keys")
