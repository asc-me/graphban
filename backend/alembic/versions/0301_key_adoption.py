"""Key adoption: keys minted before owners are swapped for session-owned ones (GRPH-2722).

`adopts_key_id` sits on the NEW key and names the unowned key it replaces; the new key's
first successful call revokes that predecessor. `adoption_error` / `adoption_failed_at`
sit on the OLD key: the last reason an adoption of it failed, so the keys page can mark it
"adoption failing" rather than let the swap fail silently. Additive and nullable — every
existing key reads as "no adoption attempted", which is what it is.

Revision ID: 0301
Revises: 0300
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0301"
down_revision: Union[str, None] = "0300"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("adopts_key_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("adoption_error", sa.String(), nullable=True))
        batch.add_column(sa.Column("adoption_failed_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_index("ix_api_keys_adopts_key_id", ["adopts_key_id"])
        batch.create_foreign_key(
            "fk_api_keys_adopts_key_id", "api_keys", ["adopts_key_id"], ["id"])


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_constraint("fk_api_keys_adopts_key_id", type_="foreignkey")
        batch.drop_index("ix_api_keys_adopts_key_id")
        batch.drop_column("adoption_failed_at")
        batch.drop_column("adoption_error")
        batch.drop_column("adopts_key_id")
