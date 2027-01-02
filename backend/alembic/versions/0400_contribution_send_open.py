"""A person sends an approved contribution preview to its target (GRPH-3567, P170).

Adds the exact preview snapshot a signed-in person approved with Send, and the target pull
request the watcher opened for it. Reversible.

Revision ID: 0400
Revises: 0399
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0400"
down_revision: Union[str, None] = "0399"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for column, kind in (
        ("commit", sa.String()),
        ("approved_at", sa.DateTime(timezone=True)),
        ("approved_by", sa.String()),
        ("approved_branch", sa.String()),
        ("approved_commit", sa.String()),
        ("approved_target_commit", sa.String()),
        ("approved_title", sa.String()),
        ("approved_description", sa.Text()),
        ("approved_target_repo", sa.String()),
        ("approved_target_branch", sa.String()),
        ("approved_preview_id", sa.String()),
        ("opening_problem", sa.Text()),
        ("pr_number", sa.Integer()),
        ("pr_url", sa.String()),
        ("opened_at", sa.DateTime(timezone=True)),
    ):
        op.add_column("contributions", sa.Column(column, kind, nullable=True))


def downgrade() -> None:
    for column in (
        "opened_at", "pr_url", "pr_number", "opening_problem",
        "approved_preview_id", "approved_target_branch", "approved_target_repo",
        "approved_description",
        "approved_title", "approved_target_commit", "approved_commit",
        "approved_branch", "approved_by", "approved_at", "commit",
    ):
        op.drop_column("contributions", column)
