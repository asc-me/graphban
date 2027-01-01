"""link actions: eight actions stored for each direction of a link (GRPH-P174).

Existing links keep today's reach: forward is all eight; back is only the
open/edit actions, and `back_fixes_only` stays true so the linked side still
opens only fixes. New links default `back_fixes_only` to false.

Revision ID: 0374
Revises: 0373
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0374"
down_revision: Union[str, None] = "0373"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ALL = ('["read_prds", "read_tickets", "read_specs", "open_prds", "open_tickets", '
        '"wait_on_tickets", "edit_prds", "edit_tickets"]')
_LEGACY_BACK = ["open_prds", "open_tickets", "edit_prds", "edit_tickets"]


def upgrade() -> None:
    # Existing rows take the default (all eight) on both sides; back is then
    # narrowed to what the linked side could do before this list existed, and
    # the fixes-only limit is stored so that narrowing is not only the list.
    op.add_column("project_links", sa.Column(
        "forward_actions", sa.JSON(), nullable=False, server_default=_ALL))
    op.add_column("project_links", sa.Column(
        "back_actions", sa.JSON(), nullable=False, server_default=_ALL))
    op.add_column("project_links", sa.Column(
        "back_fixes_only", sa.Boolean(), nullable=False, server_default=sa.false()))
    bind = op.get_bind()
    links = sa.table(
        "project_links",
        sa.column("back_actions", sa.JSON()),
        sa.column("back_fixes_only", sa.Boolean()),
    )
    bind.execute(
        links.update().values(
            back_actions=sa.bindparam("b", type_=sa.JSON()),
            back_fixes_only=True,
        ),
        {"b": _LEGACY_BACK},
    )


def downgrade() -> None:
    op.drop_column("project_links", "back_fixes_only")
    op.drop_column("project_links", "back_actions")
    op.drop_column("project_links", "forward_actions")
