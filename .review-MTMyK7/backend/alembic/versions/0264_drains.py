"""The drain record: one drain per repo, any number of scopes (GRPH-2394, PRD GRPH-P122).

`drains` is the record `gbfleet until --drain` reads each cycle; `drain_scopes` holds its PRDs
and lines with their per-scope settings. `prd_id` and `line_id` are each UNIQUE: the same PRD
in two drains is refused by the schema, not only by `add_to_drain`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0264"
down_revision: Union[str, None] = "0263"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "drains",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("repo", sa.String(), nullable=True),
        sa.Column("max_workers", sa.Integer(), nullable=True),
        sa.Column("spend_cap", sa.BigInteger(), nullable=True),
        sa.Column("merge", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("tiers", sa.JSON(), nullable=False),
        sa.Column("allows", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "name", name="uq_drain_project_name"),
    )
    op.create_index("ix_drains_project_id", "drains", ["project_id"])
    op.create_table(
        "drain_scopes",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("drain_id", sa.String(), sa.ForeignKey("drains.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("prd_id", sa.String(), nullable=True, unique=True),
        sa.Column("line_id", sa.String(), nullable=True, unique=True),
        sa.Column("priority", sa.Integer(), nullable=True),
        sa.Column("tiers", sa.JSON(), nullable=False),
        sa.Column("allows", sa.JSON(), nullable=False),
        sa.Column("max_seats", sa.Integer(), nullable=True),
        sa.Column("added_by", sa.String(), nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_drain_scopes_drain_id", "drain_scopes", ["drain_id"])


def downgrade() -> None:
    op.drop_index("ix_drain_scopes_drain_id", table_name="drain_scopes")
    op.drop_table("drain_scopes")
    op.drop_index("ix_drains_project_id", table_name="drains")
    op.drop_table("drains")
