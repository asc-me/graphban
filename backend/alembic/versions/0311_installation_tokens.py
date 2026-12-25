"""The box's cached installation tokens, minted on demand (GRPH-2870, P136 "Origin").

One row per installation and repository: the encrypted short-lived token and its expiry. A
forge call mints when the row is missing or past `expires_at`; there is no refresh timer.
Nothing exists to backfill — a box with no row mints on its next call.

Revision ID: 0311
Revises: 0310
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0311"
down_revision: Union[str, None] = "0310"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "installation_tokens",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("installation_id", sa.String(),
                  sa.ForeignKey("installations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("repo", sa.String(), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("forge", sa.String(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("minted_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("installation_id", "repo", name="uq_installation_token"),
    )
    op.create_index("ix_installation_tokens_installation_id", "installation_tokens",
                    ["installation_id"])


def downgrade() -> None:
    op.drop_index("ix_installation_tokens_installation_id", table_name="installation_tokens")
    op.drop_table("installation_tokens")
