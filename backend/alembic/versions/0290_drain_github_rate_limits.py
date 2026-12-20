"""The last GitHub rate-limit event per identity, stored on the drain (GRPH-2633).

Null is "no host has reported a GitHub rate limit", not "no limit was hit". Hosts
post their own slice under `by_host`; the record payload aggregates the last event
per identity across hosts. Nothing to backfill: a drain that has not looked has not
been held by a limit.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0290"
down_revision: Union[str, None] = "0289"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("drains", sa.Column("github_rate_limits", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("drains", "github_rate_limits")
