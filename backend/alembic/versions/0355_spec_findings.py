"""spec_findings: findings of a security review, details kept apart (GRPH-3471).

Revision ID: 0355
Revises: 0354
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0355"
down_revision: Union[str, None] = "0354"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spec_findings",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("review_id", sa.String(), sa.ForeignKey("spec_reviews.id"), nullable=False),
        sa.Column("severity", sa.String(), nullable=False),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("details", sa.String(), nullable=False, server_default=""),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("item_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_spec_findings_spec", "spec_findings", ["project_id", "slug"])


def downgrade() -> None:
    op.drop_index("ix_spec_findings_spec", table_name="spec_findings")
    op.drop_table("spec_findings")
