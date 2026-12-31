"""releases: one row per published release of a project (GRPH-3489).

Revision ID: 0359
Revises: 0358
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0359"
down_revision: Union[str, None] = "0358"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "releases",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("tag", sa.String(), nullable=False),
        sa.Column("commit", sa.String(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("commits", sa.JSON(), nullable=False),
        sa.Column("recorded_by", sa.String(), nullable=False, server_default=""),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "version", name="uq_release_version"),
    )
    op.create_index("ix_releases_project_id", "releases", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_releases_project_id", table_name="releases")
    op.drop_table("releases")
