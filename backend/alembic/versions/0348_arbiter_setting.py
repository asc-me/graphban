"""arbiter setting: one server setting, and Follow / On / Off per project (GRPH-3424, P163).

`arbiter_settings` is the server's one row (off, no model, 2 at once). `projects.arbiter_mode`
replaces `projects.arbiter_on`: a project that had the arbiter on becomes `on`, every other
`follow`. Downgrade: `on` and, with the server setting on, `follow` read as on again.

Revision ID: 0348
Revises: 0347
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0348"
down_revision: Union[str, None] = "0347"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "arbiter_settings",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("model", sa.String(), nullable=False, server_default=""),
        sa.Column("max_running", sa.Integer(), nullable=False, server_default="2"),
    )
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("arbiter_mode", sa.String(), nullable=False,
                                   server_default="follow"))
    op.execute(sa.text("UPDATE projects SET arbiter_mode = 'on' WHERE arbiter_on"))
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("arbiter_on")


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("arbiter_on", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))
    conn = op.get_bind()
    server_on = conn.execute(sa.text(
        "SELECT enabled FROM arbiter_settings WHERE id = 'server'")).scalar()
    modes = ("'on', 'follow'" if server_on else "'on'")
    conn.execute(sa.text(f"UPDATE projects SET arbiter_on = :t WHERE arbiter_mode IN ({modes})"),
                 {"t": True})
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("arbiter_mode")
    op.drop_table("arbiter_settings")
