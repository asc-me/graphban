"""system_spec ideas: a slug on documents (GRPH-3257, P156).

A system spec is a `documents` row of kind `system_spec`. `slug` is unique in the
project (`auth-flow`) and is also stored in `screen` so the existing identity
constraint versions by slug. Existing rows read as `""`. No backfill.

Revision ID: 0338
Revises: 0337
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0338"
down_revision: Union[str, None] = "0337"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("slug", sa.String(), nullable=False, server_default=""),
    )
    op.create_index("ix_documents_project_slug", "documents", ["project_id", "slug"])


def downgrade() -> None:
    op.drop_index("ix_documents_project_slug", table_name="documents")
    op.drop_column("documents", "slug")
