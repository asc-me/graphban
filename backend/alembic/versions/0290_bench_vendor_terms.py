"""A person records that a vendor's terms allow publishing its bench rows (GRPH-2651).

A published snapshot omits any vendor with no record here and lists it as withheld.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0290"
down_revision: Union[str, None] = "0289"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bench_vendor_terms",
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), primary_key=True),
        sa.Column("vendor", sa.String(32), primary_key=True),
        sa.Column("terms_url", sa.String(512), nullable=False),
        sa.Column("recorded_by", sa.String(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("bench_vendor_terms")
