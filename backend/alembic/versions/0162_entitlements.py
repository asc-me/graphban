"""`entitlements`: the org's registry of what can run model work (GRPH-1248).

Revision ID: 0162
Revises: 0161
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0162"
down_revision: Union[str, None] = "0161"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "entitlements",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("vendor", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("owner_user_id", sa.String(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("runner", sa.String(), nullable=False, server_default=""),
        sa.Column("plan", sa.String(), nullable=False, server_default=""),
        sa.Column("reset_cadence", sa.String(), nullable=False, server_default="none"),
        sa.Column("secret_ref", sa.String(), nullable=True),
        sa.Column("token_budget", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_entitlements_project_id", "entitlements", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_entitlements_project_id", table_name="entitlements")
    op.drop_table("entitlements")
