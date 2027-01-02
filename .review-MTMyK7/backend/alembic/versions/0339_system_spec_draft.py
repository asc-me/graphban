"""system_spec drafts: major.minor and the approved base (GRPH-3258, P156).

A linked idea is a draft of one PRD. `spec_major`/`spec_minor` are the `major.minor`
label; `spec_base` is the approved version the draft started from, empty when it
started from an idea. Existing `system_spec` rows take `spec_minor` from `version`
so a stored 3 reads as 0.3. Other kinds stay 0.

Revision ID: 0339
Revises: 0338
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0339"
down_revision: Union[str, None] = "0338"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("spec_major", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "documents",
        sa.Column("spec_minor", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "documents",
        sa.Column("spec_base", sa.String(), nullable=False, server_default=""),
    )
    op.execute(
        "UPDATE documents SET spec_minor = version "
        "WHERE kind = 'system_spec' AND spec_minor = 0 AND version > 0"
    )


def downgrade() -> None:
    op.drop_column("documents", "spec_base")
    op.drop_column("documents", "spec_minor")
    op.drop_column("documents", "spec_major")
