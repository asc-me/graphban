"""documents.accepted_by / accepted_commit / relayed_by: an as-built acceptance (GRPH-3269, P156).

A person accepts a system-spec idea as built and the locked row records who accepted it
(`user:<id>`) and the commit the spec was written against. relayed_by names the credential
that passed the act on when an agent relayed it; empty when the person accepted signed in.
Empty on every other row: a version locked by a PRD's approval was grilled, not accepted
as built.

Revision ID: 0342
Revises: 0341
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0342"
down_revision: Union[str, None] = "0341"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("documents", sa.Column(
        "accepted_by", sa.String(), nullable=False, server_default=""))
    op.add_column("documents", sa.Column(
        "accepted_commit", sa.String(), nullable=False, server_default=""))
    op.add_column("documents", sa.Column(
        "relayed_by", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("documents", "relayed_by")
    op.drop_column("documents", "accepted_commit")
    op.drop_column("documents", "accepted_by")
