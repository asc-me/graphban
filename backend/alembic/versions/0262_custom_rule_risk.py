"""An org's own rule carries a risk mark (GRPH-2368, GRPH-P121 "Risk mark on rules").

`custom_rules.risk` is `standard` unless the org marks the rule `high`; existing rows read
`standard`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0262"
down_revision: Union[str, None] = "0261"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("custom_rules", sa.Column("risk", sa.String(), nullable=False,
                                            server_default="standard"))


def downgrade() -> None:
    with op.batch_alter_table("custom_rules") as batch:
        batch.drop_column("risk")
