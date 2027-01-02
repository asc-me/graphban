"""secrets_scan_state: what a `secrets` run read, so the next run can read only what is new (GRPH-3185, P152 S2).

`code_scans.scan_state` is JSON on a complete `secrets` row: the tool, its version, a hash of
its rules and the last commit fully scanned. The next run reads only the commits added since
that commit when none of these changed; otherwise it reads the full history. Empty for every
other category and for rows written before this change, which reads as no state (a full run).
No backfill.

Revision ID: 0333
Revises: 0332
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0333"
down_revision: Union[str, None] = "0332"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("code_scans") as batch:
        batch.add_column(sa.Column("scan_state", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("code_scans") as batch:
        batch.drop_column("scan_state")
