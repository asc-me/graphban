"""system_spec numbering: the text-identity hash (GRPH-3259, P156).

`spec_text_hash` is the body hashed with trailing spaces on each line and the
line-ending style ignored — the one rule that decides whether a save changed the
text. Existing rows keep "" (not comparable): their first save under the rule
allocates the next minor rather than guessing sameness from a raw digest.

Revision ID: 0340
Revises: 0339
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0340"
down_revision: Union[str, None] = "0339"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("spec_text_hash", sa.String(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("documents", "spec_text_hash")
