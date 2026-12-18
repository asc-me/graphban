"""The model a vendor's usage record says ran, beside the one that was requested (GRPH-2662).

`attempt_telemetry.model` stays the child's declared model. `served_model` is what the
usage ledger recorded for that session. Nullable: every row before this, and every
attempt whose adapter wrote no readable record, has none. A null is not the request.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0287"
down_revision: Union[str, None] = "0286"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("attempt_telemetry",
                  sa.Column("served_model", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("attempt_telemetry") as batch:
        batch.drop_column("served_model")
