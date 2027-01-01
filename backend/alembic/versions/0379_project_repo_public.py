"""Projects record whether their repository is public (GRPH-3716).

`projects.repo_public` (nullable bool) and `projects.repo_public_checked_at`: GitHub's answer and
when it was read. NULL = never checked or the check failed; the public roadmap treats that as
private. Adds columns only and rewrites no row. Reversible.

Revision ID: 0379
Revises: 0378
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0379"
down_revision: Union[str, None] = "0378"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("repo_public", sa.Boolean(), nullable=True))
        batch.add_column(sa.Column("repo_public_checked_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("repo_public_checked_at")
        batch.drop_column("repo_public")
