"""contract negotiations: clauses and turns stored per link (GRPH-P174).

Revision ID: 0375
Revises: 0374
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0375"
down_revision: Union[str, None] = "0374"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OPEN = sa.text("state NOT IN ('signed', 'stopped')")


def upgrade() -> None:
    op.create_table(
        "contract_negotiations",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("link_id", sa.String(), sa.ForeignKey("project_links.id"), nullable=False),
        sa.Column("base_contract_version", sa.String(), nullable=False, server_default=""),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("turn_side", sa.String(), nullable=True),
        sa.Column("rounds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stop_reason", sa.String(), nullable=False, server_default=""),
    )
    op.create_index("ix_contract_negotiations_link_id", "contract_negotiations", ["link_id"])
    op.create_index(
        "uq_contract_negotiation_open_link", "contract_negotiations", ["link_id"], unique=True,
        postgresql_where=_OPEN, sqlite_where=_OPEN)
    op.create_table(
        "contract_negotiation_clauses",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("negotiation_id", sa.String(),
                  sa.ForeignKey("contract_negotiations.id"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("written_by_side", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("accepted_by", sa.JSON(), nullable=False),
    )
    op.create_index("ix_contract_clauses_negotiation", "contract_negotiation_clauses",
                    ["negotiation_id", "position"])
    op.create_table(
        "contract_negotiation_turns",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("negotiation_id", sa.String(),
                  sa.ForeignKey("contract_negotiations.id"), nullable=False),
        sa.Column("clause_id", sa.Integer(),
                  sa.ForeignKey("contract_negotiation_clauses.id"), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("side", sa.String(), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=True),
        sa.Column("verb", sa.String(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_contract_turns_negotiation", "contract_negotiation_turns",
                    ["negotiation_id", "round"])


def downgrade() -> None:
    op.drop_table("contract_negotiation_turns")
    op.drop_table("contract_negotiation_clauses")
    op.drop_table("contract_negotiations")
