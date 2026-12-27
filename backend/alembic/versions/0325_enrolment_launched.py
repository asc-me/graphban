"""What the supervisor launched on a seat (GRPH-3117).

`gbfleet` knows the vendor, model and tier it starts a child on, and until now the ledger
had them only when the child repeated them at registration. Nullable, no backfill: every
seat before this has none, and null reads as "no supervisor said".
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0325"
down_revision: Union[str, None] = "0324"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("enrolments", sa.Column("launched", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("enrolments") as batch:
        batch.drop_column("launched")
