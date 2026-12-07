"""A PRD's opt-in to a standing watcher (GRPH-P115 D2)."""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0256"
down_revision: Union[str, None] = "0255"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("prds", sa.Column(
        "watcher_opt_in", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("prds", "watcher_opt_in")
