"""The watcher's last look at a contribution target branch (GRPH-3720, P170).

Adds `repo_contributions.last_look`, a JSON object holding when the watcher looked,
whether it failed, commits behind, whether a trial merge conflicts and how many files
conflict, the target commit and a short fixed failure phrase. Nullable until a watcher
reports; cleared when the method, target or target branch changes. Reversible.

Revision ID: 0384
Revises: 0383
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0384"
down_revision: Union[str, None] = "0383"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "repo_contributions",
        sa.Column("last_look", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("repo_contributions", "last_look")
