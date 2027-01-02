"""Which repository an item builds in (GRPH-2690, P127 "Several repositories per project").

Nullable, nothing to backfill: NULL builds in the project's first repository, which is
where every existing item already builds.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0294"
down_revision: Union[str, None] = "0293"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column("repo", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("items", "repo")
