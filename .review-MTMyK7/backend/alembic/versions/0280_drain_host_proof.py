"""The secret that lets a restarted host keep its id (GRPH-2596).

A restart registers a new supervisor agent while the old row is still inside the
lease window. `host_proof` is the secret the last accepted declaration returned;
the host stores it beside its id and sends it next time. A different agent that
presents the current secret is that same machine, and the row keeps its id.
`prior_agent_id` and `prior_proof` remember the agent a copied secret displaced,
for one declaration, so that agent can take the id back. Existing rows gain the
columns as NULL: they have not been issued a proof.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0280"
down_revision: Union[str, None] = "0279"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.add_column(sa.Column("host_proof", sa.String(), nullable=True))
        batch.add_column(sa.Column("prior_agent_id", sa.String(), nullable=True))
        batch.add_column(sa.Column("prior_proof", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.drop_column("prior_proof")
        batch.drop_column("prior_agent_id")
        batch.drop_column("host_proof")
