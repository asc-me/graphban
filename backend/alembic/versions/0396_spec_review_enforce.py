"""Advise first, then block (GRPH-3476, P165).

Adds `spec_review_levels` (off, advise or enforce, per project), `spec_verdict_acceptances`
(an owner's accepted risk on a rule that differs) and `spec_findings.rating` / `rated_by`.
Reversible.

Revision ID: 0396
Revises: 0395
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0396"
down_revision: Union[str, None] = "0395"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spec_review_levels",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("level", sa.String(), nullable=False, server_default="advise"),
        sa.Column("set_by", sa.String(), nullable=False, server_default=""),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ux_spec_review_levels_project", "spec_review_levels", ["project_id"],
                    unique=True)
    op.create_table(
        "spec_verdict_acceptances",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("rule", sa.String(), nullable=False),
        sa.Column("accepted_by", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_spec_verdict_acceptances_spec", "spec_verdict_acceptances",
                    ["project_id", "slug"])
    op.add_column("spec_findings", sa.Column("rating", sa.String(), nullable=True))
    op.add_column("spec_findings", sa.Column("rated_by", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("spec_findings", "rated_by")
    op.drop_column("spec_findings", "rating")
    op.drop_index("ix_spec_verdict_acceptances_spec", table_name="spec_verdict_acceptances")
    op.drop_table("spec_verdict_acceptances")
    op.drop_index("ux_spec_review_levels_project", table_name="spec_review_levels")
    op.drop_table("spec_review_levels")
