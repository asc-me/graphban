"""The last rule-pull outcome the publication push consults (GRPH-1764, GRPH-P90 The push).

`rule_decision_pull` stores an applied version only. A pull that failed, and a pull that
returned no version, have nowhere to live there. The push reads these columns so a later
earned-row change does not publish specs while the pull is still unknown.

- `rule_pull_state` empty: no failure is remembered. The ledger's not_pulled or pulled stands.
  That empty is not `unknown`.
- `unknown`: the last pull failed. `rule_pull_reason` names it. Specs wait until a pull succeeds.
- `not_published`: the last pull returned no version.
- `ok`: the last pull succeeded.

Data effect: existing deployments read empty, so a push renders whatever the ledger already holds.

Revision ID: 0254
Revises: 0253
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0254"
down_revision: Union[str, None] = "0253"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sync_storage_config", sa.Column(
        "rule_pull_state", sa.String(length=16), nullable=False, server_default=""))
    op.add_column("sync_storage_config", sa.Column(
        "rule_pull_reason", sa.String(length=400), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("sync_storage_config", "rule_pull_reason")
    op.drop_column("sync_storage_config", "rule_pull_state")
