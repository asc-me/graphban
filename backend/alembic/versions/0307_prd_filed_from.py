"""Where a PRD filed through a project link came from (GRPH-2914).

Three nullable columns, the same facts `items` carries since 0277. Nothing to
backfill: before this, a PRD could not be filed through a link, so null is the true
negative. A filed PRD names the linking project, the agent (null when the call had
none) and the key.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0307"
down_revision: Union[str, None] = "0306"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("prds", sa.Column("filed_from_project_id", sa.String(), nullable=True))
    op.add_column("prds", sa.Column("filed_by_agent_id", sa.String(), nullable=True))
    op.add_column("prds", sa.Column("filed_by_key_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("prds", "filed_by_key_id")
    op.drop_column("prds", "filed_by_agent_id")
    op.drop_column("prds", "filed_from_project_id")
