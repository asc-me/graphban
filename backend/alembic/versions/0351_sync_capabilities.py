"""sync_link capabilities seen and sync_project last report (GRPH-3440).

Adds `sync_link.triage_facts_seen` / `detail_sharing_seen` (false for every row) and
`sync_project.reported_sends` / `reported_detail_sharing` (null). Reversible.

Revision ID: 0351
Revises: 0350
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0351"
down_revision: Union[str, None] = "0350"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("sync_link") as batch:
        batch.add_column(sa.Column(
            "triage_facts_seen", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column(
            "detail_sharing_seen", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("sync_project") as batch:
        batch.add_column(sa.Column("reported_sends", sa.String(), nullable=True))
        batch.add_column(sa.Column("reported_detail_sharing", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sync_project") as batch:
        batch.drop_column("reported_detail_sharing")
        batch.drop_column("reported_sends")
    with op.batch_alter_table("sync_link") as batch:
        batch.drop_column("detail_sharing_seen")
        batch.drop_column("triage_facts_seen")
