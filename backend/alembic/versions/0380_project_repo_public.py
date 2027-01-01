"""Projects record whether their repository is public (GRPH-3716).

`projects.repo_public` (nullable bool) and `projects.repo_public_checked_at`: GitHub's answer and
when it was read for the primary repository. `projects.repo_visibility` is the per-repository
map the public roadmap reads, keyed by the repository a pull request URL names. NULL / missing
= never checked or the check failed; the public roadmap treats that as private. Adds columns
only and rewrites no row. Reversible.

Revision ID: 0380
Revises: 0379
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0380"
down_revision: Union[str, None] = "0379"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("repo_public", sa.Boolean(), nullable=True))
        batch.add_column(sa.Column("repo_public_checked_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("repo_visibility", sa.JSON(), nullable=False, server_default="{}"))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("repo_visibility")
        batch.drop_column("repo_public_checked_at")
        batch.drop_column("repo_public")
