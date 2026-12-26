"""sync_state is keyed by (project_id, prd_id), as a PRD is (GRPH-3149).

It was keyed by `prd_id` alone, so two projects that each hold `PRD-2` shared one row: the
second one's sync overwrote the first one's history.

An existing row names no project. It goes to the project whose sync wrote it, decided from
what the row holds, in this order:

1. One project holds a PRD with that id: that project.
2. Several do: the one whose PRD body, current or in a version, hashes to `last_hash`.
3. Several bodies match, or none does: the one whose PRD title gives `file_name`.

Anything else is dropped, and so is a row whose PRD is gone. A dropped row loses no content:
the next sync adopts a file that is identical to the ledger and reports any other as a
conflict.

Revision ID: 0329
Revises: 0328
"""
import hashlib
import re
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0329"
down_revision: Union[str, None] = "0328"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Copies of drive_sync._hash and drive_sync._safe_name as they stood here: an applied
# migration must not change when the service does.
def _hash(body: str) -> str:
    return hashlib.sha256((body or "").strip().encode("utf-8")).hexdigest()


def _file_name(prd_id: str, title: str) -> str:
    safe = re.sub(r"[^\w \-]", "", title or "").strip()[:60] or prd_id
    return f"{prd_id} — {safe}.md"


def _writer(bind, row) -> str | None:
    """The project whose sync wrote this row, or None when the row does not say."""
    prds = bind.execute(sa.text(
        "SELECT project_id, title, body FROM prds WHERE id = :id"), {"id": row.prd_id}).all()
    if len(prds) < 2:
        return prds[0].project_id if prds else None
    bodies = [(p.project_id, p.body) for p in prds]
    bodies += [(v.project_id, v.body) for v in bind.execute(sa.text(
        "SELECT project_id, body FROM prd_versions WHERE prd_id = :id"), {"id": row.prd_id})]
    by_hash = {project for project, body in bodies if _hash(body) == row.last_hash}
    if len(by_hash) == 1:
        return by_hash.pop()
    by_name = {p.project_id for p in prds
               if (not by_hash or p.project_id in by_hash)
               and _file_name(row.prd_id, p.title) == row.file_name}
    return by_name.pop() if len(by_name) == 1 else None


def _columns() -> list[sa.Column]:
    return [
        sa.Column("file_name", sa.String(), nullable=False),
        sa.Column("last_hash", sa.String(), nullable=False),
        sa.Column("object_hash", sa.String(), nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


_OLD = sa.table("sync_state", sa.column("prd_id", sa.String), sa.column("file_name", sa.String),
                sa.column("last_hash", sa.String), sa.column("object_hash", sa.String),
                sa.column("updated_at", sa.DateTime(timezone=True)))


def _values(row) -> dict:
    return {"prd_id": row.prd_id, "file_name": row.file_name or "",
            "last_hash": row.last_hash or "", "object_hash": row.object_hash or "",
            "updated_at": row.updated_at or datetime.now(timezone.utc)}


def upgrade() -> None:
    bind = op.get_bind()
    kept = []
    for row in bind.execute(sa.select(_OLD)).all():
        project_id = _writer(bind, row)
        if project_id is not None:
            kept.append({"project_id": project_id, **_values(row)})
    op.drop_table("sync_state")
    table = op.create_table(
        "sync_state",
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), primary_key=True),
        sa.Column("prd_id", sa.String(), primary_key=True),
        *_columns(),
    )
    if kept:
        op.bulk_insert(table, kept)


def downgrade() -> None:
    # The old key holds one row per PRD id. An id two projects synced has no single owner, so
    # neither row is kept; the next sync adopts identical files.
    bind = op.get_bind()
    rows = bind.execute(sa.select(_OLD)).all()
    ids = [r.prd_id for r in rows]
    kept = [_values(r) for r in rows if ids.count(r.prd_id) == 1]
    op.drop_table("sync_state")
    table = op.create_table(
        "sync_state", sa.Column("prd_id", sa.String(), primary_key=True), *_columns())
    if kept:
        op.bulk_insert(table, kept)
