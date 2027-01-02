"""`projects.repos` — the repositories a project owns, normalized (GRPH-2689).

A product split across `web` and `api` repositories is one project with two repositories,
not two projects. `repo_url` stays, as the FIRST entry, for older clients that read one
string; the service keeps the two in step on every write (services/projects.set_repos).

Backfilled from `repo_url`: a project that named its repository has a one-entry list, and a
project that never did has `[]` — which, like a NULL `repo_url`, means "nobody said", never
"this project has no repository".

Revision ID: 0295
Revises: 0294
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0295"
down_revision: Union[str, None] = "0294"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("repos", sa.JSON(), nullable=False, server_default="[]"))
    projects = sa.table("projects", sa.column("id", sa.String()),
                        sa.column("repo_url", sa.String()), sa.column("repos", sa.JSON()))
    conn = op.get_bind()
    rows = conn.execute(sa.select(projects.c.id, projects.c.repo_url)
                        .where(projects.c.repo_url.isnot(None))).all()
    for pid, url in rows:
        if (url or "").strip():
            conn.execute(projects.update().where(projects.c.id == pid)
                         .values(repos=[url.strip()]))


def downgrade() -> None:
    op.drop_column("projects", "repos")
