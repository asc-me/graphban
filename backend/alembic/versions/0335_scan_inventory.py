"""scan_inventory: the latest dependency inventory per project, and each record's totals (GRPH-3186, P152 S2).

`scan_inventories` holds one row per project: the latest complete `inventory` run's document,
its commit and time. A new complete run replaces it; the replaced document is not kept.
`code_scans.inventory_components` / `inventory_no_licence` are a complete inventory record's
two totals, kept on the record after its document is replaced. Null for every other row and
for rows written before this change. No backfill.

Revision ID: 0335
Revises: 0334
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0335"
down_revision: Union[str, None] = "0334"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("code_scans") as batch:
        batch.add_column(sa.Column("inventory_components", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("inventory_no_licence", sa.Integer(), nullable=True))
    op.create_table(
        "scan_inventories",
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), primary_key=True),
        sa.Column("scan_id", sa.String(), nullable=False),
        sa.Column("scanned_sha", sa.String(), nullable=False),
        sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("components", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("no_licence", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("document", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_table("scan_inventories")
    with op.batch_alter_table("code_scans") as batch:
        batch.drop_column("inventory_no_licence")
        batch.drop_column("inventory_components")
