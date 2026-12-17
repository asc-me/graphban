"""The box's release channel, Stable or Beta (GRPH-2624).

Existing rows gain `stable`. A box upgraded from before this column reads as
Stable, which is also what a box with no choice stored reads as.

Renumbered from 0282 after GRPH-2612 took that revision for drain reservation waits.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0283"
down_revision: Union[str, None] = "0282"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("auto_update_config") as batch:
        batch.add_column(sa.Column(
            "release_channel", sa.String(length=16), nullable=False, server_default="stable"))


def downgrade() -> None:
    with op.batch_alter_table("auto_update_config") as batch:
        batch.drop_column("release_channel")
