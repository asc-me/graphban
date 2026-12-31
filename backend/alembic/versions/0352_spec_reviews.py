"""spec_reviews: a security review of a spec version at a commit (GRPH-3470).

Revision ID: 0352
Revises: 0351
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0352"
down_revision: Union[str, None] = "0351"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spec_reviews",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("spec_version", sa.String(), nullable=False),
        sa.Column("commit", sa.String(), nullable=False),
        sa.Column("reviewer", sa.String(), nullable=False, server_default=""),
        sa.Column("sound", sa.JSON(), nullable=False),
        sa.Column("not_checked", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_spec_reviews_spec", "spec_reviews", ["project_id", "slug"])


def downgrade() -> None:
    op.drop_index("ix_spec_reviews_spec", table_name="spec_reviews")
    op.drop_table("spec_reviews")
