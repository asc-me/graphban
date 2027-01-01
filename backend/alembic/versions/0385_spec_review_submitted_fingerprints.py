"""spec review: fingerprints a review submitted, including duplicates (GRPH-3469).

Revision ID: 0385
Revises: 0384
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0385"
down_revision: Union[str, None] = "0384"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("spec_reviews", sa.Column("submitted_fingerprints", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("spec_reviews", "submitted_fingerprints")
