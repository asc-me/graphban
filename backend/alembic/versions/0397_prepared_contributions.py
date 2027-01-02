"""Prepared contributions for a target branch (GRPH-3566, P170).

Adds `contributions`, the request a person makes when they pick finished tickets to send
to a target, with the preview the watcher built (branch, files, size, plain title and
description) and the dependencies on unpicked tickets. File versions sent with a
contribution continue to live in `contribution_sent_files`. Reversible.

Revision ID: 0396
Revises: 0396
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0397"
down_revision: Union[str, None] = "0396"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "contributions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(),
                  sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("repo", sa.String(), nullable=False),
        sa.Column("target_repo", sa.String(), nullable=True),
        sa.Column("target_branch", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False, server_default="requested"),
        sa.Column("requested_by", sa.String(), nullable=True),
        sa.Column("items", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("dependencies", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("branch", sa.String(), nullable=True),
        sa.Column("target_commit", sa.String(), nullable=True),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("files", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("prepared_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_contributions_project_id", "contributions", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_contributions_project_id", table_name="contributions")
    op.drop_table("contributions")
