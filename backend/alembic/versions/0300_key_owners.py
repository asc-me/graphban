"""Key owners: session, person, or org, and the act that revoked each key (GRPH-2720).

Every key minted after this ships records exactly one owner. NULL `owner_kind` is a
key minted before owners — those keep working (GRPH-2722). `revoked_act` names the
single act that revoked a key; `successor_id` is the replacement, kept as history
after the successor itself is revoked.

Revision ID: 0300
Revises: 0299
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0300"
down_revision: Union[str, None] = "0299"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("owner_kind", sa.String(), nullable=True))
        batch.add_column(sa.Column("owner_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("revoked_act", sa.String(), nullable=True))
        batch.add_column(sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("revoked_by_user_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("successor_id", sa.String(), nullable=True))
        batch.create_index("ix_api_keys_owner_id", ["owner_id"])
        batch.create_foreign_key(
            "fk_api_keys_revoked_by_user_id", "users", ["revoked_by_user_id"], ["id"])
        batch.create_foreign_key(
            "fk_api_keys_successor_id", "api_keys", ["successor_id"], ["id"])


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_constraint("fk_api_keys_successor_id", type_="foreignkey")
        batch.drop_constraint("fk_api_keys_revoked_by_user_id", type_="foreignkey")
        batch.drop_index("ix_api_keys_owner_id")
        batch.drop_column("successor_id")
        batch.drop_column("revoked_by_user_id")
        batch.drop_column("revoked_at")
        batch.drop_column("revoked_act")
        batch.drop_column("owner_id")
        batch.drop_column("owner_kind")
