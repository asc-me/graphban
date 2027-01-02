"""A bench baseline records the adapter and gbfleet version that produced it (GRPH-2646).

A published snapshot row names both. Existing rows gain empty strings: not reported, which
the snapshot shows as null rather than inventing a value.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0287"
down_revision: Union[str, None] = "0286"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("bench_baselines") as batch:
        batch.add_column(sa.Column("adapter", sa.String(32), nullable=False, server_default=""))
        batch.add_column(sa.Column("gbfleet_version", sa.String(32), nullable=False,
                                   server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("bench_baselines") as batch:
        batch.drop_column("gbfleet_version")
        batch.drop_column("adapter")
