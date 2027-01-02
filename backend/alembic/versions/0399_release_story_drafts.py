"""The saved draft of a release story (GRPH-3779, P177).

Adds `release_story_drafts`: one row per (project, version) with its state, how many tickets are
done, the drafted cards and the tickets a person edited. `heartbeat_at` is written while a
worker drafts, so a worker start can tell a live draft from one whose process died. Reversible.

Revision ID: 0399
Revises: 0398
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0399"
down_revision: Union[str, None] = "0398"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "release_story_drafts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False, server_default="running"),
        sa.Column("tickets_done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cards_done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cards", sa.JSON(), nullable=False),
        sa.Column("edited", sa.JSON(), nullable=False),
        sa.Column("commits", sa.JSON(), nullable=False),
        sa.Column("stop_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error", sa.String(), nullable=False, server_default=""),
        sa.Column("started_by", sa.String(), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("project_id", "version", name="uq_release_story_draft"),
    )
    op.create_index("ix_release_story_drafts_project_id", "release_story_drafts", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_release_story_drafts_project_id", table_name="release_story_drafts")
    op.drop_table("release_story_drafts")
