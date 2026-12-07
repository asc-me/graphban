"""Machines keep the harness bridge token a same-host `gban` reported (GRPH-2084).

Stored encrypted (`secrets.encrypt`), so a local harness can be used in one click without a
person copying the token out of `~/.graphban/harness.json`.

Revision ID: 0243
Revises: 0242
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0243"
down_revision: Union[str, None] = "0242"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("machines", sa.Column("bridge_token", sa.String(), nullable=False,
                                        server_default=""))


def downgrade() -> None:
    op.drop_column("machines", "bridge_token")
