"""prds.grill_spec_hashes: the spec drafts the grill read at the last answer (GRPH-3267, P156).

`{slug: content_hash}` of every draft the PRD owned when the last answer was recorded.
A draft saved or linked after that does not match, so the grill holds and unread text
is not locked. Empty on every existing row: the next answer writes the record.

Revision ID: 0346
Revises: 0345
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0346"
down_revision: Union[str, None] = "0345"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("prds", sa.Column(
        "grill_spec_hashes", sa.JSON(), nullable=False, server_default="{}"))


def downgrade() -> None:
    op.drop_column("prds", "grill_spec_hashes")
