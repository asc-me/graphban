"""The pieces of a block, and which grain of work an attempt measured (GRPH-2840, P141).

`block_pieces` holds one row per piece of a block item. `attempt_telemetry.piece_id` names the
piece an attempt built, and `attempt_telemetry.grain` says whether the row measures a piece, a
whole block, or neither. NULL on both is a plain item, which is what every existing row is.

Revision ID: 0307
Revises: 0306
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0307"
down_revision: Union[str, None] = "0306"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "block_pieces",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("item_id", sa.String(), sa.ForeignKey("items.id"), nullable=False),
        sa.Column("piece", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("job", sa.Text(), nullable=False, server_default=""),
        sa.Column("touchpoints", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="waiting"),
        sa.Column("tier", sa.String(16), nullable=True),
        sa.Column("vendor", sa.String(32), nullable=True),
        sa.Column("model", sa.String(64), nullable=True),
        sa.Column("attempts", sa.JSON(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("item_id", "piece", name="uq_block_piece"),
    )
    op.create_index("ix_block_pieces_project_id", "block_pieces", ["project_id"])
    op.create_index("ix_block_pieces_item_id", "block_pieces", ["item_id"])
    with op.batch_alter_table("attempt_telemetry") as batch:
        batch.add_column(sa.Column("piece_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("grain", sa.String(16), nullable=True))
        batch.create_foreign_key("fk_attempt_telemetry_piece", "block_pieces",
                                 ["piece_id"], ["id"])
        batch.create_index("ix_attempt_telemetry_piece_id", ["piece_id"])


def downgrade() -> None:
    with op.batch_alter_table("attempt_telemetry") as batch:
        batch.drop_index("ix_attempt_telemetry_piece_id")
        batch.drop_constraint("fk_attempt_telemetry_piece", type_="foreignkey")
        batch.drop_column("grain")
        batch.drop_column("piece_id")
    op.drop_table("block_pieces")
