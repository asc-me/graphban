"""One-way project links on this deployment (GRPH-2575, PRD GRPH-P130).

A row names the two projects, who created the link and when. `rule_spec_ids` and
`contract_spec_ids` start empty: none attached, not an unwritten field. The unique
constraint is the direction, so A→B and B→A are two rows. A project cannot link to
itself. There are no existing rows, so the JSON columns need no server default.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0275"
down_revision: Union[str, None] = "0274"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "project_links",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("from_project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("to_project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("created_by_agent_id", sa.String(), nullable=True),
        sa.Column("created_by_key_id", sa.String(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rule_spec_ids", sa.JSON(), nullable=False),
        sa.Column("contract_spec_ids", sa.JSON(), nullable=False),
        sa.UniqueConstraint("from_project_id", "to_project_id", name="uq_project_link_direction"),
        sa.CheckConstraint("from_project_id != to_project_id", name="ck_project_link_not_self"),
    )
    op.create_index("ix_project_links_to_project_id", "project_links", ["to_project_id"])


def downgrade() -> None:
    op.drop_index("ix_project_links_to_project_id", table_name="project_links")
    op.drop_table("project_links")
