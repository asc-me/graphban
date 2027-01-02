"""Home graduates out of onboarding (GRPH-2342, GRPH-P119).

`projects.established_at` records the first time a project met the established thresholds,
so the one-way rule survives a restart. `watcher_reports` holds each standing watcher's
latest cycle and interval, so Home can tell a silent watcher from zero stalled drains.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0260"
down_revision: Union[str, None] = "0259"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("established_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "watcher_reports",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("watcher", sa.String(), primary_key=True),
        sa.Column("event", sa.String(32), nullable=False, server_default=""),
        sa.Column("every_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("watcher_reports")
    op.drop_column("projects", "established_at")
