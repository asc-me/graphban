"""A bounce records the reviewer's kind (GRPH-2369, GRPH-P121 "Bounce kind").

`items.bounce_kind` holds `defect` or `record` for the item's last bounce, or NULL when the
reviewer named none. NULL is never read as either class.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0261"
down_revision: Union[str, None] = "0260"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column("bounce_kind", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("items", "bounce_kind")
