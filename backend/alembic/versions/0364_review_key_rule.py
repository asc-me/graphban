"""projects.review_key_rule: advise (default) or enforce (GRPH-P168).

Every existing project is at `advise`. Reversible.

Revision ID: 0364
Revises: 0363
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0364"
down_revision: Union[str, None] = "0363"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column(
            "review_key_rule", sa.String(), nullable=False, server_default="advise"))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("review_key_rule")
