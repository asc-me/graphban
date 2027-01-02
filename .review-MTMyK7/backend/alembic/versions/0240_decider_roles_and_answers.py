"""Per-job decider pointers and the shared decider answer store (GRPH-P105 S1).

Revision ID: 0240
Revises: 0239
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0240"
down_revision: Union[str, None] = "0239"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("decider_roles", sa.JSON(), nullable=True))
    op.add_column("deployment_config", sa.Column("decider_roles", sa.JSON(), nullable=True))
    op.create_table(
        "decider_answers",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job", sa.String(), nullable=False),
        sa.Column("head", sa.String(), nullable=False, server_default=""),
        sa.Column("state_hash", sa.String(), nullable=False),
        sa.Column("answer", sa.JSON(), nullable=True),
        sa.Column("abstained", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("calibration", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job", "head", "state_hash", name="uq_decider_answer"),
    )
    op.create_index("ix_decider_answers_job", "decider_answers", ["job"])


def downgrade() -> None:
    op.drop_index("ix_decider_answers_job", table_name="decider_answers")
    op.drop_table("decider_answers")
    op.drop_column("deployment_config", "decider_roles")
    op.drop_column("projects", "decider_roles")
