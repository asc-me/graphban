"""project_links consent: a link waits for the other project's owner (GRPH-3496).

Adds `consent` (existing rows become `live`, so no link that exists today is switched off),
`agreed_by_user_id`, `agreed_at`, `decided_at`, `decided_by_user_id`. Reversible.

Revision ID: 0362
Revises: 0361
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0362"
down_revision: Union[str, None] = "0361"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("project_links") as batch:
        batch.add_column(sa.Column("consent", sa.String(), nullable=False, server_default="live"))
        batch.add_column(sa.Column("agreed_by_user_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("agreed_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("decided_by_user_id", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("project_links") as batch:
        for col in ("decided_by_user_id", "decided_at", "agreed_at", "agreed_by_user_id", "consent"):
            batch.drop_column(col)
