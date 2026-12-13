"""The vendor session an attempt ran in (GRPH-2447, P125 "Warm rework").

`attempt_telemetry.session_id` is the id the child's own CLI reported, and `session_at` is
when the supervisor read it at the child's exit. A bounced item whose builder session is
inside the window is resumed in it; a row with no session id starts fresh, which is every
row that exists when this ships.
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
                  sa.Column("session_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("attempt_telemetry", "session_at")
    op.drop_column("attempt_telemetry", "session_id")
