"""Target readability of a contribution setting (GRPH-3556, P170).

Adds `repo_contributions.target_state` (unknown | readable | unreadable) and
`repo_contributions.target_checked_at`, written by the watcher's read report with the time
the target was read. The GitHub login itself is never stored. Reversible.

Revision ID: 0374
Revises: 0373
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0374"
down_revision: Union[str, None] = "0373"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "repo_contributions",
        sa.Column("target_state", sa.String(), nullable=False, server_default="unknown"),
    )
    op.add_column(
        "repo_contributions",
        sa.Column("target_checked_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("repo_contributions", "target_checked_at")
    op.drop_column("repo_contributions", "target_state")
