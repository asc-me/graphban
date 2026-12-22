"""Archive the scratch projects of bench runs that already posted (GRPH-2656).

`bench.post_result` archives a run's scratch project on any post that carries the run,
partial or not: a run posts once. This retires the ones left behind before that. A
scratch project whose run has a posted baseline — partial or complete — is archived
once and its keys revoked. A run with no baseline (still open) is left alone.

Revision ID: 0296
Revises: 0295
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0296"
down_revision: Union[str, None] = "0295"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_POSTED = ("SELECT r.project_id FROM bench_runs r WHERE EXISTS "
           "(SELECT 1 FROM bench_baselines b WHERE b.run_id = r.id)")


def upgrade() -> None:
    op.execute(
        "UPDATE projects SET archived_at = CURRENT_TIMESTAMP, "
        "archived_reason = 'bench run posted its baseline: scratch project retired (GRPH-2656)' "
        f"WHERE archived_at IS NULL AND id IN ({_POSTED})")
    op.execute(f"UPDATE api_keys SET revoked = TRUE WHERE project_id IN ({_POSTED})"
               if op.get_bind().dialect.name == "postgresql" else
               f"UPDATE api_keys SET revoked = 1 WHERE project_id IN ({_POSTED})")


def downgrade() -> None:
    pass  # an archive is reversible by a person in Settings; nothing to undo here
