"""The installations catalog pull: what the box knows, and what it does not (GRPH-2846, P136).

`installation_catalog` is one row holding the revision the next pull sends as `since`, when
the last pull succeeded, and why the last one failed. A failed pull writes only that row; the
cached `installations` stay.

`installations.base_hash` is the console's version of a row. NULL means the console holds no
version of it, so a snapshot does not replace it; every row that exists before this migration
was saved on this box and reads that way. `installations.token_stop` records that the org
answered a token pull with `org_secret_missing` or `unknown_installation`.

Revision ID: 0306
Revises: 0305
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0306"
down_revision: Union[str, None] = "0305"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "installation_catalog",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=True),
        sa.Column("deployment", sa.String(), nullable=False, server_default=""),
        sa.Column("pulled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure", sa.String(), nullable=False, server_default=""),
    )
    op.add_column("installations", sa.Column("base_hash", sa.String(), nullable=True))
    op.add_column("installations", sa.Column("token_stop", sa.String(), nullable=True))
    op.add_column("installations",
                  sa.Column("token_stopped_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("installations", "token_stopped_at")
    op.drop_column("installations", "token_stop")
    op.drop_column("installations", "base_hash")
    op.drop_table("installation_catalog")
