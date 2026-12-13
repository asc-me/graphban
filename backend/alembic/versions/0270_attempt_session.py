"""The adapter's session on an attempt record (GRPH-2449, P125 "Warm rework").

`attempt_telemetry.session_id` is the session id the child's CLI reported and
`last_turn_at` when its last turn ended. Both nullable: every row before this, and every
attempt whose adapter reports no session, has none — and resumes nothing.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0270"
down_revision: Union[str, None] = "0269"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("attempt_telemetry",
                  sa.Column("session_id", sa.String(length=128), nullable=True))
    op.add_column("attempt_telemetry",
                  sa.Column("last_turn_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("attempt_telemetry") as batch:
        batch.drop_column("last_turn_at")
        batch.drop_column("session_id")
