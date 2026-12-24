"""Standing-watcher opt-in defaults on, from the org (GRPH-2726).

`organizations.watcher_opt_in_on_approval` is new and on. `projects.watcher_opt_in_on_approval`
becomes nullable: NULL inherits the org default, true/false is the project's own override.

Existing projects: true stays an explicit on. False becomes NULL (inherit) unless an event
records a person setting it (the GRPH-2406 setter writes `watcher_opt_in_on_approval` only on
a change, so with the value false any such event means a person turned it off), in which case
it stays an explicit off. No PRD is touched: the setting is read only at approval, so a PRD
approved before this ships keeps the opt-in it has.

Revision ID: 0302
Revises: 0301
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0302"
down_revision: Union[str, None] = "0301"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("organizations") as batch:
        batch.add_column(sa.Column("watcher_opt_in_on_approval", sa.Boolean(), nullable=False,
                                   server_default=sa.true()))
    with op.batch_alter_table("projects") as batch:
        batch.alter_column("watcher_opt_in_on_approval", existing_type=sa.Boolean(),
                           nullable=True, server_default=None)
    op.execute(sa.text(
        "UPDATE projects SET watcher_opt_in_on_approval = NULL "
        "WHERE watcher_opt_in_on_approval = false AND NOT EXISTS ("
        "  SELECT 1 FROM events e WHERE e.action = 'watcher_opt_in_on_approval' "
        "  AND e.target_type = 'project' AND e.target_id = projects.id)"))


def downgrade() -> None:
    op.execute(sa.text(
        "UPDATE projects SET watcher_opt_in_on_approval = false "
        "WHERE watcher_opt_in_on_approval IS NULL"))
    with op.batch_alter_table("projects") as batch:
        batch.alter_column("watcher_opt_in_on_approval", existing_type=sa.Boolean(),
                           nullable=False, server_default=sa.false())
    with op.batch_alter_table("organizations") as batch:
        batch.drop_column("watcher_opt_in_on_approval")
