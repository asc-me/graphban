"""link actions: eight actions stored for each direction of a link (GRPH-P174).

Existing links keep today's reach: forward is all eight; back is only the
open/edit actions (the linked side opens fixes, with reads and waits off).

Revision ID: 0372
Revises: 0371
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0372"
down_revision: Union[str, None] = "0371"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ALL = ('["read_prds", "read_tickets", "read_specs", "open_prds", "open_tickets", '
        '"wait_on_tickets", "edit_prds", "edit_tickets"]')



def upgrade() -> None:
    # Existing rows take the default (all eight) on both sides; back is then
    # narrowed to what the linked side could do before this list existed.
    op.add_column("project_links", sa.Column(
        "forward_actions", sa.JSON(), nullable=False, server_default=_ALL))
    op.add_column("project_links", sa.Column(
        "back_actions", sa.JSON(), nullable=False, server_default=_ALL))
    bind = op.get_bind()
    links = sa.table("project_links", sa.column("back_actions", sa.JSON()))
    bind.execute(links.update().values(back_actions=sa.bindparam("b", type_=sa.JSON())),
                 {"b": ["open_prds", "open_tickets", "edit_prds", "edit_tickets"]})


def downgrade() -> None:
    op.drop_column("project_links", "back_actions")
    op.drop_column("project_links", "forward_actions")
