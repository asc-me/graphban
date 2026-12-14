"""Harness model inventory: which models each harness offers on each machine (GRPH-2279).

`models` NULL is unknown (the harness cannot be asked); an empty list is a harness that listed
no models. Data effect: a new table, empty on existing deployments.

Revision ID: 0255
Revises: 0254
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0255"
down_revision: Union[str, None] = "0254"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "harness_model_inventory",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("machine", sa.String(length=200), nullable=False),
        sa.Column("harness", sa.String(length=80), nullable=False),
        sa.Column("binary_version", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("models", sa.JSON(), nullable=True),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "machine", "harness", name="uq_harness_model_inventory"),
    )
    op.create_index("ix_harness_model_inventory_project_id", "harness_model_inventory",
                    ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_harness_model_inventory_project_id", table_name="harness_model_inventory")
    op.drop_table("harness_model_inventory")
