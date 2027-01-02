"""License acceptance on users (GRPH-2107, GRPH-P109).

`license_version_accepted` / `license_accepted_at` record which shipped license an account
agreed to and when. Both nullable and NOT backfilled: an existing account has agreed to
nothing on record, so it is sent to the accept screen on its next sign-in.

Revision ID: 0246
Revises: 0245
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0246"
down_revision: Union[str, None] = "0245"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("license_version_accepted", sa.String(), nullable=True))
    op.add_column("users", sa.Column("license_accepted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "license_accepted_at")
    op.drop_column("users", "license_version_accepted")
