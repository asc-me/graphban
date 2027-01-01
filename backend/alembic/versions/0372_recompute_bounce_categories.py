"""Recompute stored send-back categories from the stored reasons (GRPH-3687).

Revision ID: 0372
Revises: 0371

The old mapper filed a reason under `tests` whenever it held "test" or "spec" anywhere, and
reviewers say which tests they ran. `bounce_category` on `attempt_telemetry` and
`harness_review_checks` is recomputed with the current mapper from the reason that attempt
kept:

- a delegation's attempt: `delegations.bounce_reason`, copied when the attempt was bounced
- a block piece's attempt: the `reason` of the returned attempt in `block_pieces.attempts`

An attempt whose reason was not kept is left as it is. The item's `bounce_reason` is not used:
a later bounce rewrites it, so it may be another attempt's.

Core SQL only, as in 0159. Idempotent. `downgrade` does nothing: the old value is a function
of the same reason and nothing reads the field.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0372"
down_revision: Union[str, None] = "0371"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_delegations = sa.table(
    "delegations", sa.column("id"), sa.column("outcome"), sa.column("bounce_reason"))
_checks = sa.table(
    "harness_review_checks", sa.column("id"), sa.column("delegation_id"), sa.column("verdict"),
    sa.column("bounce_category"))
_telemetry = sa.table(
    "attempt_telemetry", sa.column("id"), sa.column("delegation_id"), sa.column("outcome"),
    sa.column("bounce_category"))
_pieces = sa.table("block_pieces", sa.column("id"), sa.column("attempts", sa.JSON))


def backfill(bind) -> int:
    """Rewrite the categories that differ; return how many rows changed."""
    from app.services import harness

    categories: dict[str, str] = {}
    for did, reason in bind.execute(
            sa.select(_delegations.c.id, _delegations.c.bounce_reason)
            .where(_delegations.c.outcome == "bounced")):
        said = harness.said_reason(reason)
        if said:
            categories[did] = harness.bounce_category(said)

    pieces: dict[str, str] = {}
    for _id, attempts in bind.execute(sa.select(_pieces.c.id, _pieces.c.attempts)).all():
        for attempt in attempts or []:
            # A piece bounced with its block was given the review's reason, which the attempt
            # does not keep; only a returned attempt holds the one it was filed from.
            if (attempt.get("state") == "returned" and attempt.get("outcome") == "bounced"
                    and attempt.get("telemetry") and harness.said_reason(attempt.get("reason"))):
                pieces[attempt["telemetry"]] = harness.bounce_category(attempt["reason"])

    changed = 0
    for table, ended in ((_telemetry, _telemetry.c.outcome), (_checks, _checks.c.verdict)):
        rows = bind.execute(sa.select(table.c.id, table.c.delegation_id, table.c.bounce_category)
                            .where(ended == "bounced")).all()
        for row_id, did, stored in rows:
            new = categories.get(did) if did else (
                pieces.get(row_id) if table is _telemetry else None)
            if new is not None and new != stored:
                bind.execute(table.update().where(table.c.id == row_id)
                             .values(bounce_category=new))
                changed += 1
    return changed


def upgrade() -> None:
    backfill(op.get_bind())


def downgrade() -> None:
    pass
