"""Where an attempt's token counts were read from (GRPH-2715).

`tokens_in` / `tokens_out` stay null when nobody reported them. `token_source` says
which record filled them: `ledger` (Qwen's usage file, because the stream had none)
or `stream` (the vendor result). Nullable: every row before this, and every attempt
that reported no tokens, has none. A null is not zero and not the launch source.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0298"
down_revision: Union[str, None] = "0297"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("attempt_telemetry",
                  sa.Column("token_source", sa.String(length=16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("attempt_telemetry") as batch:
        batch.drop_column("token_source")
