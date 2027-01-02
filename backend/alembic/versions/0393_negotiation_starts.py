"""Agent starts on a contract negotiation's turns (GRPH-3675, P174).

Adds `negotiation_starts`: one row per start of an agent on one turn, with a unique
`open_slot` so the database allows one open start per turn. Reversible.

Revision ID: 0393
Revises: 0392
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0393"
down_revision: Union[str, None] = "0392"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "negotiation_starts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("negotiation_id", sa.String(),
                  sa.ForeignKey("contract_negotiations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("side", sa.String(), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("seat_id", sa.String(), nullable=False, server_default=""),
        sa.Column("key_id", sa.String(), nullable=False, server_default=""),
        sa.Column("machine", sa.String(), nullable=False, server_default=""),
        sa.Column("model", sa.String(), nullable=False, server_default=""),
        sa.Column("harness", sa.String(), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ending", sa.String(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("open_slot", sa.String(), nullable=True),
    )
    op.create_index("ix_negotiation_starts_negotiation_id", "negotiation_starts",
                    ["negotiation_id"])
    op.create_index("ix_negotiation_starts_open_slot", "negotiation_starts", ["open_slot"],
                    unique=True)


def downgrade() -> None:
    op.drop_index("ix_negotiation_starts_open_slot", table_name="negotiation_starts")
    op.drop_index("ix_negotiation_starts_negotiation_id", table_name="negotiation_starts")
    op.drop_table("negotiation_starts")
