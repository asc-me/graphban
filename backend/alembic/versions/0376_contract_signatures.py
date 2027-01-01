"""contract signatures and the send-back note (GRPH-P174).

Revision ID: 0376
Revises: 0375
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0376"
down_revision: Union[str, None] = "0375"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("contract_negotiations", sa.Column(
        "send_back_note", sa.Text(), nullable=False, server_default=""))
    op.create_table(
        "contract_signatures",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("negotiation_id", sa.String(),
                  sa.ForeignKey("contract_negotiations.id"), nullable=False),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("contract_hash", sa.String(), nullable=False),
        sa.Column("clauses", sa.JSON(), nullable=False),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cleared_reason", sa.String(), nullable=False, server_default=""),
    )
    op.create_index("ix_contract_signatures_negotiation", "contract_signatures",
                    ["negotiation_id"])


def downgrade() -> None:
    op.drop_table("contract_signatures")
    op.drop_column("contract_negotiations", "send_back_note")
