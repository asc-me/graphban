"""spec review setting: required or not, with the reason it was turned off (GRPH-3465).

Revision ID: 0370
Revises: 0370
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0371"
down_revision: Union[str, None] = "0370"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spec_review_settings",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("reason", sa.String(), nullable=False, server_default=""),
        sa.Column("set_by", sa.String(), nullable=False, server_default=""),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ux_spec_review_settings_spec", "spec_review_settings",
                    ["project_id", "slug"], unique=True)


def downgrade() -> None:
    op.drop_index("ux_spec_review_settings_spec", table_name="spec_review_settings")
    op.drop_table("spec_review_settings")
