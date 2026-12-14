"""What a warm rework did to an attempt record (GRPH-2447, P125 "Warm rework").

`attempt_telemetry.resumed_session` is the adapter session this attempt RESUMED, posted by the
supervisor when it starts a child with the adapter's resume. NULL means the attempt started
fresh. The item's resume count is the number of its rows where this is set, so it is kept in
the ledger and a drain restart does not reset it.

`context_full` is the adapter's own "context is full" signal for this attempt, posted at child
exit. NULL means the adapter reported none (every row before this, every adapter with no such
signal).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0271"
down_revision: Union[str, None] = "0270"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("attempt_telemetry",
                  sa.Column("resumed_session", sa.String(length=128), nullable=True))
    op.add_column("attempt_telemetry",
                  sa.Column("context_full", sa.Boolean(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("attempt_telemetry") as batch:
        batch.drop_column("context_full")
        batch.drop_column("resumed_session")
