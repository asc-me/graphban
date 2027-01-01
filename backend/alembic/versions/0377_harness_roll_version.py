"""harness_rollups.roll_version: recompute E1 after protocol-compliance scoring changed.

Existing rows default to 1. A fresh roll writes `harness.ROLL_VERSION` (3).
Only E1 stores protocol passes. Signed-off counts always mean ticket sign-offs.
`_roll_if_stale_on` re-rolls any week whose stored version is behind, so the
Harness page does not mix the old E1 meaning (failures only, ~0%) with the new
one (every finished attempt). Reversible.

Revision ID: 0376
Revises: 0376
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0377"
down_revision: Union[str, None] = "0376"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("harness_rollups") as batch:
        batch.add_column(sa.Column("roll_version", sa.Integer(), nullable=False,
                                   server_default="1"))
        batch.add_column(sa.Column("protocol_passed", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("harness_rollups") as batch:
        batch.drop_column("protocol_passed")
        batch.drop_column("roll_version")
