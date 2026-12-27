"""scan_sub_results: a `config` scan's three sub-results (GRPH-3159, P152 S1).

`code_scans.sub_results` is JSON naming each of `settings`, `encryption` and `logging` with
its own producer result (`not_read` when the record did not read it). `scan_findings.sub_result`
names the sub-result a finding counts under. Both are empty for every other category and for
rows written before this change. No backfill.

Revision ID: 0331
Revises: 0330
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0331"
down_revision: Union[str, None] = "0330"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("code_scans") as batch:
        batch.add_column(sa.Column("sub_results", sa.Text(), nullable=False, server_default=""))
    with op.batch_alter_table("scan_findings") as batch:
        batch.add_column(sa.Column("sub_result", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("scan_findings") as batch:
        batch.drop_column("sub_result")
    with op.batch_alter_table("code_scans") as batch:
        batch.drop_column("sub_results")
