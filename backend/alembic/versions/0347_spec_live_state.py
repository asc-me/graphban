"""documents.spec_state / spec_flag: a locked spec version going live (GRPH-3268, P156).

`spec_state` is empty (approved), `live` or `superseded`; `spec_flag` names the item that
was reopened after the version went live. Existing locked rows were accepted or approved
before live meant anything separate, so every locked row starts as it was read: the newest
non-pending one per slug is live and older ones superseded, but a version a PRD's
approval produced while that PRD has an open item starts approved.

Revision ID: 0347
Revises: 0346
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0347"
down_revision: Union[str, None] = "0346"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("documents", sa.Column(
        "spec_state", sa.String(), nullable=False, server_default=""))
    op.add_column("documents", sa.Column(
        "spec_flag", sa.String(), nullable=False, server_default=""))
    conn = op.get_bind()
    # A version a PRD's approval produced is approved, not live, while that PRD still has an
    # open item; an accepted idea (accepted_by set) and a Stack snapshot were live at once.
    open_prds = {(r[0], r[1]) for r in conn.execute(sa.text(
        "SELECT DISTINCT project_id, prd_id FROM items "
        "WHERE prd_id IS NOT NULL AND status <> 'done'")).fetchall()}
    rows = conn.execute(sa.text(
        "SELECT id, project_id, slug, prd_id, accepted_by FROM documents "
        "WHERE kind = 'system_spec' AND status = 'approved' "
        "ORDER BY project_id, slug, version")).fetchall()
    approved = {rid for rid, pid, _s, prd, by in rows
                if prd and not by and (pid, prd) in open_prds}
    newest_live: dict[tuple[str, str], str] = {}
    for rid, pid, slug, _prd, _by in rows:
        if rid not in approved:
            newest_live[(pid, slug)] = rid
    seen_live: set[tuple[str, str]] = set()
    for rid, pid, slug, _prd, _by in reversed(rows):
        key = (pid, slug)
        if rid in approved:
            continue
        state = "live" if newest_live.get(key) == rid else "superseded"
        seen_live.add(key)
        conn.execute(sa.text("UPDATE documents SET spec_state = :s WHERE id = :i"),
                     {"s": state, "i": rid})


def downgrade() -> None:
    op.drop_column("documents", "spec_flag")
    op.drop_column("documents", "spec_state")
