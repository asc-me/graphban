"""Harness rollups: roll_version and protocol passes, so E1 is recomputed and never mixed.

`harness_rollups.roll_version`: existing rows default to 1. A fresh roll writes
`harness.ROLL_VERSION` (3). `_roll_if_stale_on` re-rolls any week whose stored version is
behind, so the Harness page does not mix the old E1 meaning (failures only, ~0%) with the
new one (every finished attempt).

`harness_rollups.protocol_passed` and `platform_rollups.protocol_passed`: only E1 stores
protocol passes. Signed-off counts always mean ticket sign-offs. An E1 row whose
`protocol_passed` is null was written before this change and readers leave it out.

Adds columns only and rewrites no row. Reversible.

Revision ID: 0378
Revises: 0377
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0378"
down_revision: Union[str, None] = "0377"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("harness_rollups") as batch:
        batch.add_column(sa.Column("roll_version", sa.Integer(), nullable=False,
                                   server_default="1"))
        batch.add_column(sa.Column("protocol_passed", sa.Integer(), nullable=True))
    with op.batch_alter_table("platform_rollups") as batch:
        batch.add_column(sa.Column("protocol_passed", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("platform_rollups") as batch:
        batch.drop_column("protocol_passed")
    with op.batch_alter_table("harness_rollups") as batch:
        batch.drop_column("protocol_passed")
        batch.drop_column("roll_version")
