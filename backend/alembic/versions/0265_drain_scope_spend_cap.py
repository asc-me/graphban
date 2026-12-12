"""A drain scope's own spend ceiling (GRPH-2400, PRD GRPH-P122 "Spend").

`drain_scopes.spend_cap` is the optional hard ceiling per scope, in tokens over a rolling 24
hours. NULL is "this scope sets none": the drain's shared cap and the deployment and org
limits still apply. A ceiling only ever stops its own scope earlier.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0265"
down_revision: Union[str, None] = "0264"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("drain_scopes", sa.Column("spend_cap", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("drain_scopes", "spend_cap")
