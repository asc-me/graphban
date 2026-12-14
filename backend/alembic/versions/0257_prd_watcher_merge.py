"""A PRD's merge choice inside its watcher opt-in (GRPH-P115 D2)."""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0257"
down_revision: Union[str, None] = "0256"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("prds", sa.Column(
        "watcher_merge", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("prds", "watcher_merge")
