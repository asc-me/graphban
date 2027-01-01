"""Contribution methods per project repository (GRPH-3554, P170).

Adds `repo_contributions`: one row per project repository with its method
(own/fork/follow/shared), target repository and branch, whether clean updates merge by
themselves, and paths never sent. No row reads as `own`. Reversible.

Revision ID: 0370
Revises: 0369
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0370"
down_revision: Union[str, None] = "0369"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "repo_contributions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("repo", sa.String(), nullable=False),
        sa.Column("method", sa.String(), nullable=False, server_default="own"),
        sa.Column("target_repo", sa.String(), nullable=True),
        sa.Column("target_branch", sa.String(), nullable=True),
        sa.Column("auto_merge", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("never_sent_paths", sa.JSON(), nullable=False, server_default="[]"),
        sa.UniqueConstraint("project_id", "repo", name="uq_repo_contributions_project_repo"),
    )
    op.create_index("ix_repo_contributions_project_id", "repo_contributions", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_repo_contributions_project_id", table_name="repo_contributions")
    op.drop_table("repo_contributions")
