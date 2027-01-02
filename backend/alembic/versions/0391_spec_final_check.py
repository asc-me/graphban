"""Store change verdicts and the final check (GRPH-3475, P165).

Adds `spec_change_verdicts` so an earlier match can be reused, and `spec_final_checks`
so close reads a stored result rather than a list the client sends. Reversible.

Revision ID: 0391
Revises: 0390
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0391"
down_revision: Union[str, None] = "0390"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spec_change_verdicts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("spec_version", sa.String(), nullable=False, server_default=""),
        sa.Column("commit", sa.String(), nullable=False),
        sa.Column("verdicts", sa.JSON(), nullable=False),
        sa.Column("recorded_by", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_spec_change_verdicts_spec", "spec_change_verdicts",
                    ["project_id", "slug"])
    op.create_table(
        "spec_final_checks",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("prd_id", sa.String(), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("spec_version", sa.String(), nullable=False),
        sa.Column("commit", sa.String(), nullable=False),
        sa.Column("verdicts", sa.JSON(), nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("counts", sa.JSON(), nullable=False),
        sa.Column("recorded_by", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ux_spec_final_checks_prd_spec", "spec_final_checks",
                    ["prd_id", "slug", "spec_version"], unique=True)


def downgrade() -> None:
    op.drop_index("ux_spec_final_checks_prd_spec", table_name="spec_final_checks")
    op.drop_table("spec_final_checks")
    op.drop_index("ix_spec_change_verdicts_spec", table_name="spec_change_verdicts")
    op.drop_table("spec_change_verdicts")
