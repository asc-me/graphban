"""spec_publish.held_hash: the console's name for the version of a spec this box holds (GRPH-2531).

Spec sync protocol 2 (graphban-control docs/spec-sync-contract.md, sections 4 and 7). The
console assigns the `base_hash` of a version written in the console, so the version the box
holds cannot be derived from its body. `base_hash` stays the hash of the body as it was at
the last sync (an unpushed local change is a body whose hash differs from it); `held_hash`
is the console's `latest.base_hash` for that version, the `parent_hash` of the next push.
Empty until a protocol 2 console answers for the spec.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0273"
down_revision: Union[str, None] = "0272"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("spec_publish", sa.Column("held_hash", sa.String(), nullable=False,
                                            server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("spec_publish") as batch:
        batch.drop_column("held_hash")
