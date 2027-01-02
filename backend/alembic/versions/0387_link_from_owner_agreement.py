"""A link needs an owner of each project to agree (GRPH-3740).

Adds nullable `project_links.from_agreed_by_user_id` and `from_agreed_at`, the asking
project's owner agreeing. Existing rows keep their consent: a live link stays live.
Reversible.

Revision ID: 0387
Revises: 0386
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0387"
down_revision: Union[str, None] = "0386"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("project_links", sa.Column(
        "from_agreed_by_user_id", sa.String(), nullable=True))
    op.add_column("project_links", sa.Column(
        "from_agreed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("project_links", "from_agreed_at")
    op.drop_column("project_links", "from_agreed_by_user_id")
