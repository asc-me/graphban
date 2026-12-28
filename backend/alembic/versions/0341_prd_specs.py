"""prd_specs: a PRD's reliance on a system spec at approval (GRPH-3261, P156).

One row per approval act per slug: the approved version the PRD's draft relied on
(`relies_on`) and the version the approval locked (`produces`). `produces` empty is
"no change, no version" — the draft was identical to its base, so no new major exists
and the PRD is recorded as relying on the base. A cited idea is never linked and never
gets a row. `settled_version` is the slug's row counter the approval settled through:
the PRD's drafts at or below it are history.

Revision ID: 0341
Revises: 0340
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0341"
down_revision: Union[str, None] = "0340"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "prd_specs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("prd_id", sa.String(), nullable=False),
        sa.Column("slug", sa.String(), nullable=False, server_default=""),
        sa.Column("relies_on", sa.String(), nullable=False, server_default=""),
        sa.Column("produces", sa.String(), nullable=False, server_default=""),
        sa.Column("settled_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_prd_specs_prd_id", "prd_specs", ["prd_id"])


def downgrade() -> None:
    op.drop_index("ix_prd_specs_prd_id", table_name="prd_specs")
    op.drop_table("prd_specs")
