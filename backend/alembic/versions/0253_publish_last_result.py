"""The box's last publish result and last published commit (GRPH-1765, GRPH-P90 Publish facts).

- `sync_storage_config.publish_result` / `publish_reason` / `publish_at`: the word the last
  finished push answered and why. Empty means no push has finished, which the panel shows as
  `not_run` — an absence, not a result.
- `published_commit` / `published_remote` / `published_branch` / `published_at`: the last
  commit this box published. A failed push never clears them.
- `previous_url` / `previous_branch`: the org destination an unlink or a changed URL replaced.
  Shown muted on the panel and never used as a publish target.

Data effect: existing deployments read `not_run` with no published commit and no previous URL.

Revision ID: 0253
Revises: 0252
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0253"
down_revision: Union[str, None] = "0252"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_STRINGS = (
    ("publish_result", 32),
    ("publish_reason", 400),
    ("published_commit", 64),
    ("published_remote", 1024),
    ("published_branch", 255),
    ("previous_url", 1024),
    ("previous_branch", 255),
)


def upgrade() -> None:
    for name, length in _STRINGS:
        op.add_column("sync_storage_config", sa.Column(
            name, sa.String(length=length), nullable=False, server_default=""))
    op.add_column("sync_storage_config", sa.Column(
        "publish_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sync_storage_config", sa.Column(
        "published_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("sync_storage_config", "published_at")
    op.drop_column("sync_storage_config", "publish_at")
    for name, _ in reversed(_STRINGS):
        op.drop_column("sync_storage_config", name)
