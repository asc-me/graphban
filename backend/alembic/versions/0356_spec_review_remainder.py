"""spec review remainder: reviewed-by facts, untrue statements, finding state (GRPH-3472).

Revision ID: 0356
Revises: 0355
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0356"
down_revision: Union[str, None] = "0355"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_REVIEW = [
    sa.Column("model", sa.String(), nullable=False, server_default=""),
    sa.Column("independent", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("not_true", sa.JSON(), nullable=True),
    sa.Column("decisions", sa.JSON(), nullable=True),
    sa.Column("section_hashes", sa.JSON(), nullable=True),
]
_FINDING = [
    sa.Column("spec_part", sa.String(), nullable=False, server_default=""),
    sa.Column("confirmation", sa.String(), nullable=False, server_default="not confirmed"),
    sa.Column("recommendation", sa.String(), nullable=False, server_default=""),
    sa.Column("state", sa.String(), nullable=False, server_default="open"),
    sa.Column("fixed_by_item", sa.String(), nullable=True),
    sa.Column("accepted_by", sa.String(), nullable=True),
    sa.Column("accepted_reason", sa.String(), nullable=True),
    sa.Column("accepted_until", sa.DateTime(timezone=True), nullable=True),
]


def upgrade() -> None:
    for c in _REVIEW:
        op.add_column("spec_reviews", c.copy())
    for c in _FINDING:
        op.add_column("spec_findings", c.copy())


def downgrade() -> None:
    for c in reversed(_FINDING):
        op.drop_column("spec_findings", c.name)
    for c in reversed(_REVIEW):
        op.drop_column("spec_reviews", c.name)
