"""Tier scorers: a logistic regression stored as data (GRPH-P107 S1, D2).

Revision ID: 0242
Revises: 0241
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0242"
down_revision: Union[str, None] = "0241"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tier_scorers",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("job", sa.String(), nullable=False, server_default="delegation.tier"),
        sa.Column("feature_names", sa.JSON(), nullable=False),
        sa.Column("means", sa.JSON(), nullable=False),
        sa.Column("scales", sa.JSON(), nullable=False),
        sa.Column("coefficients", sa.JSON(), nullable=False),
        sa.Column("intercept", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cheap_model", sa.String(), nullable=False, server_default=""),
        sa.Column("corpus", sa.JSON(), nullable=False),
        sa.Column("s0", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("tier_scorers")
