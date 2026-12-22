"""A planner's reach acknowledgement lives on the item, not one delegation (GRPH-2727).

`items.reach_ack` is `{by, reason, at}` or NULL (nobody acknowledged). Nullable, nothing to
backfill: every existing item is unacknowledged, which is exactly how it is judged today.
`delegations.reach_ack_by` records whose item acknowledgement a delegation used; NULL when
none was. Both are additive reads — no existing row changes meaning.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0297"
down_revision: Union[str, None] = "0296"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column("reach_ack", sa.JSON(), nullable=True))
    op.add_column("delegations", sa.Column("reach_ack_by", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("delegations", "reach_ack_by")
    op.drop_column("items", "reach_ack")
