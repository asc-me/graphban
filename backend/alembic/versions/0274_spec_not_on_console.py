"""Spec sync protocol 2: the not-on-console mark and the held-report digest (GRPH-2532).

graphban-control docs/spec-sync-contract.md, section 7.

- `spec_publish.not_on_console_at` and `remote_spec.not_on_console_at`: when a protocol 2 pull
  first came back without a spec the box holds. The console purged it; the box keeps its copy,
  shows it as not on the console and does not push it again by itself. NULL on every existing
  row: nothing was ever read as purged before this.
- `projects.spec_held_digest`: a digest of the last `POST /api/sync/specs/held` report the
  console acknowledged for the project. Empty on every existing row, so the first protocol 2
  sync reports what the box holds.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0274"
down_revision: Union[str, None] = "0273"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("spec_publish", sa.Column("not_on_console_at", sa.DateTime(timezone=True),
                                            nullable=True))
    op.add_column("remote_spec", sa.Column("not_on_console_at", sa.DateTime(timezone=True),
                                           nullable=True))
    op.add_column("projects", sa.Column("spec_held_digest", sa.String(), nullable=False,
                                        server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("spec_held_digest")
    with op.batch_alter_table("remote_spec") as batch:
        batch.drop_column("not_on_console_at")
    with op.batch_alter_table("spec_publish") as batch:
        batch.drop_column("not_on_console_at")
