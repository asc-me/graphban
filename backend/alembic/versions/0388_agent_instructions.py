"""Keep what an agent was told (GRPH-3731, P176).

Adds `agent_instructions` (the instruction text by its hash, with the skill versions it
named), `delegations.instructions_hash`, and `delegations.instructions_brief` (the brief
handed over at delegate time). Nullable: an attempt with no hash reads "not recorded".
Reversible.

Revision ID: 0388
Revises: 0387
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0388"
down_revision: Union[str, None] = "0387"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "agent_instructions",
        sa.Column("hash", sa.String(64), primary_key=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("skills", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("text_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_agent_instructions_last_used_at", "agent_instructions",
                    ["last_used_at"])
    op.add_column("delegations", sa.Column("instructions_hash", sa.String(64), nullable=True))
    op.add_column("delegations", sa.Column("instructions_brief", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("delegations", "instructions_brief")
    op.drop_column("delegations", "instructions_hash")
    op.drop_index("ix_agent_instructions_last_used_at", table_name="agent_instructions")
    op.drop_table("agent_instructions")
