"""touch_predictions: the inferred touch-areas of an item without touchpoints (GRPH-3219).

One row per item: the code paths its text inferred, and `basis`, a digest of everything the
inference read. In the database because the API runs several worker processes, and a cache in
one of them is cold in the others. Derived data: no backfill, and dropping it loses nothing.

Revision ID: 0337
Revises: 0336
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0337"
down_revision: Union[str, None] = "0336"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "touch_predictions",
        sa.Column("item_id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("basis", sa.String(), nullable=False),
        sa.Column("paths", sa.JSON(), nullable=False),
    )
    op.create_index("ix_touch_predictions_project_id", "touch_predictions", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_touch_predictions_project_id", table_name="touch_predictions")
    op.drop_table("touch_predictions")
