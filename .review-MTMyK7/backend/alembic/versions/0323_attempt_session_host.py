"""The host that ran an attempt's adapter session (GRPH-3101).

An adapter keeps its sessions on the machine that ran them, so a drain on another host
cannot resume one. `session_host` is the saved id of that machine, posted with
`session_id`. Nullable: every row before this, and every post from an older `gbfleet`,
has none. A null is "not recorded", and the drain then looks for the session locally.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0323"
down_revision: Union[str, None] = "0322"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("attempt_telemetry",
                  sa.Column("session_host", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("attempt_telemetry") as batch:
        batch.drop_column("session_host")
