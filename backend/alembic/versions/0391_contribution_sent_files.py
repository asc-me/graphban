"""Sent file versions of a contribution (GRPH-3563, P170).

Adds `contribution_sent_files` recording repository, contribution, path and file version
for every file sent to a target. An update reads them to tell whether the target's version
of a conflicting file is exactly the version sent. Reversible.

Revision ID: 0387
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
        "contribution_sent_files",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(),
                  sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("repo", sa.String(), nullable=False),
        sa.Column("contribution_id", sa.String(), nullable=False),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("file_version", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "project_id", "repo", "contribution_id", "path",
            name="uq_contribution_sent_files_project_repo_contribution_path",
        ),
    )
    op.create_index(
        "ix_contribution_sent_files_project_id", "contribution_sent_files", ["project_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_contribution_sent_files_project_id", table_name="contribution_sent_files")
    op.drop_table("contribution_sent_files")
