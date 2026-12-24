"""The installation record: one connector on one shelf, granted onto projects (GRPH-2845, P136).

`installations.connector` is a plain string; the known list lives in code, so an unknown value
from the console needs no migration. `connector`, `shelf` and `holder` carry no length, so a
value this box has never heard of cannot be refused by the column either. `shelf` NULL is
`unknown`, never `forge` by default.
`installation_grants.reach` is `reachable`, `unreachable` or `unknown`.

Revision ID: 0305
Revises: 0304
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0305"
down_revision: Union[str, None] = "0304"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "installations",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("shelf", sa.String(), nullable=True),
        sa.Column("connector", sa.String(), nullable=False),
        sa.Column("account_label", sa.String(), nullable=False, server_default=""),
        sa.Column("permissions", sa.JSON(), nullable=False),
        sa.Column("key_fingerprint", sa.String(), nullable=True),
        sa.Column("holder", sa.String(), nullable=True),
        sa.Column("holder_deployment_id", sa.String(), nullable=True),
        sa.Column("local_copy", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "installation_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("installation_id", sa.String(),
                  sa.ForeignKey("installations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("repo_url", sa.String(), nullable=False, server_default=""),
        sa.Column("reach", sa.String(length=16), nullable=False, server_default="unknown"),
        sa.UniqueConstraint("installation_id", "project_id", "repo_url",
                            name="uq_installation_grant"),
    )
    op.create_index("ix_installation_grants_installation_id", "installation_grants",
                    ["installation_id"])
    op.create_index("ix_installation_grants_project_id", "installation_grants", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_installation_grants_project_id", table_name="installation_grants")
    op.drop_index("ix_installation_grants_installation_id", table_name="installation_grants")
    op.drop_table("installation_grants")
    op.drop_table("installations")
