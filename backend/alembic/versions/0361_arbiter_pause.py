"""arbiter pause: a machine out of quota or signed out (GRPH-3429).

Revision ID: 0359
Revises: 0357
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0361"
down_revision: Union[str, None] = "0360"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "arbiter_pauses",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("machine", sa.String(), nullable=False, unique=True),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False, server_default=""),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resume_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reset_known", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_table("arbiter_pauses")
