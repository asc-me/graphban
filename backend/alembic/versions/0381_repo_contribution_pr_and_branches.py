"""PR answer and target branch counts on a contribution setting (GRPH-3717, P170).

Adds `repo_contributions.target_can_open_pr` (true | false | null) and
`repo_contributions.branches` (a JSON list of `{name, merged_count}`, busiest first, at
most 20), both reported by the watcher with the time it read the target. A report that
omits them is accepted; a changed target clears them. Reversible.

Revision ID: 0381
Revises: 0380
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0381"
down_revision: Union[str, None] = "0380"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "repo_contributions",
        sa.Column("target_can_open_pr", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "repo_contributions",
        sa.Column("branches", sa.JSON(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    op.drop_column("repo_contributions", "branches")
    op.drop_column("repo_contributions", "target_can_open_pr")
