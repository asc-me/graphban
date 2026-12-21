"""How long a displaced drain host can take its id back (GRPH-2596).

A copied `host_proof` is accepted once, and `prior_agent_id` / `prior_proof`
remember who it displaced. That right used to end on the new holder's next
declaration. A clone declares twice in a row whenever its leases change, so
the live original then found neither secret and was refused. `prior_seen_at`
is the displaced row's `seen_at` at the moment it was displaced. The right
lasts until that time plus the drain's lease window, which is as long as that
agent could still be live. A restart's dead agent ages out after one window.
Existing rows gain the column as NULL: no displacement is in progress.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0281"
down_revision: Union[str, None] = "0280"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.add_column(sa.Column("prior_seen_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.drop_column("prior_seen_at")
