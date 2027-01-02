"""A seat's batch (GRPH-2495, P125 "Batched hotspots").

`enrolments.batch_of` is the id of the first seat of the batch this seat was minted into: the
seat bound to the seed item. NULL on the seed and on every seat that is not a batch mate. Two
agents on seats of one batch are one worker process, so they are not independent reviewers of
each other's items.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0272"
down_revision: Union[str, None] = "0271"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("enrolments", sa.Column("batch_of", sa.String(), nullable=True))
    op.create_index("ix_enrolments_batch_of", "enrolments", ["batch_of"])


def downgrade() -> None:
    op.drop_index("ix_enrolments_batch_of", table_name="enrolments")
    with op.batch_alter_table("enrolments") as batch:
        batch.drop_column("batch_of")
