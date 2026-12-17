"""A drain host's own random id (GRPH-2596, P131 "The host id").

`drain_hosts.host` is the hostname the host reported, and two machines can report the
same one, so it stops being the identity. `host_id` is the id the host saved and
declared. It is unique per drain when set; NULL is a declaration that carried none
(an older client), and several of those may share a drain because NULL does not
collide with NULL. Existing rows gain the column as NULL — they were not given an
id they never declared.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0279"
down_revision: Union[str, None] = "0278"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.add_column(sa.Column("host_id", sa.String(), nullable=True))
        batch.drop_constraint("uq_drain_host", type_="unique")
        batch.create_unique_constraint("uq_drain_host_id", ["drain_id", "host_id"])


def downgrade() -> None:
    with op.batch_alter_table("drain_hosts") as batch:
        batch.drop_constraint("uq_drain_host_id", type_="unique")
        batch.create_unique_constraint("uq_drain_host", ["drain_id", "host"])
        batch.drop_column("host_id")
