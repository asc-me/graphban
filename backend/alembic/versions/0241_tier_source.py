"""The tier decider's basis on delegations and attempt telemetry (GRPH-P105 S3, D3).

Revision ID: 0241
Revises: 0240
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0241"
down_revision: Union[str, None] = "0240"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("delegations", sa.Column("tier_basis", sa.String(16), nullable=True))
    op.add_column("attempt_telemetry", sa.Column("tier_source", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("attempt_telemetry", "tier_source")
    op.drop_column("delegations", "tier_basis")
