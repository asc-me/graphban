"""documents.spec_state / spec_flag: a locked spec version going live (GRPH-3268, P156).

`spec_state` is empty (approved), `live` or `superseded`; `spec_flag` names the item that
was reopened after the version went live. Existing locked rows were accepted or approved
before live meant anything separate, so every locked system_spec row starts as it was
read: the newest one per slug is live, the older ones superseded.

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
    rows = conn.execute(sa.text(
        "SELECT id, project_id, slug, version FROM documents "
        "WHERE kind = 'system_spec' AND status = 'approved' "
        "ORDER BY project_id, slug, version")).fetchall()
    newest: dict[tuple[str, str], str] = {}
    for rid, pid, slug, _v in rows:
        newest[(pid, slug)] = rid
    for rid, pid, slug, _v in rows:
        state = "live" if newest[(pid, slug)] == rid else "superseded"
        conn.execute(sa.text("UPDATE documents SET spec_state = :s WHERE id = :i"),
                     {"s": state, "i": rid})


def downgrade() -> None:
    op.drop_column("documents", "spec_flag")
    op.drop_column("documents", "spec_state")
