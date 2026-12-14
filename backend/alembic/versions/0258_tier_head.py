"""The tier scorer head that routed a delegation and its attempt (GRPH-2315)."""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0258"
down_revision: Union[str, None] = "0257"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("delegations", sa.Column("tier_head", sa.String(128), nullable=True))
    op.add_column("attempt_telemetry", sa.Column("tier_head", sa.String(128), nullable=True))


def downgrade() -> None:
    op.drop_column("attempt_telemetry", "tier_head")
    op.drop_column("delegations", "tier_head")
