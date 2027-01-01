"""Re-band stored attempts now that description length no longer counts (GRPH-3688).

Revision ID: 0375
Revises: 0374

`harness.size_band` used to call a ticket L at 2,400 description characters. It now reads
touchpoints only, so the stored band, and the H4 tag cut from it, are recomputed here with
that same function. Otherwise one cell would hold old and new attempts under two meanings.

`harness_rollups` are sums over `attempt_telemetry`, so this does not edit them: it stamps
`rolled_at` on each week that had a row change, and the app re-rolls those weeks at boot
(`harness.reroll_rebanded`). A week with no raw rows left is the surviving record and stays as
it is. Tables that hold other instances' aggregates (platform contributions, capability
priors) are replaced by their senders, not here. A row whose item is gone is left alone.

Core SQL only, as in 0159. Idempotent. `backfill(bind, dry_run=True)` counts without writing.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0375"
down_revision: Union[str, None] = "0374"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_telemetry = sa.table(
    "attempt_telemetry", sa.column("id"), sa.column("project_id"), sa.column("item_id"),
    sa.column("piece_id"), sa.column("delegation_id"), sa.column("size_band"),
    sa.column("capabilities", sa.JSON), sa.column("capabilities_at_delegate", sa.JSON),
    sa.column("derived_at", sa.DateTime(timezone=True)))
_checks = sa.table(
    "harness_review_checks", sa.column("id"), sa.column("item_id"), sa.column("size_band"),
    sa.column("capabilities", sa.JSON))
_delegations = sa.table(
    "delegations", sa.column("id"), sa.column("item_id"),
    sa.column("capabilities_at_delegate", sa.JSON))
_items = sa.table("items", sa.column("id"), sa.column("touchpoints", sa.JSON))
_pieces = sa.table("block_pieces", sa.column("id"), sa.column("touchpoints", sa.JSON))
_rollups = sa.table(
    "harness_rollups", sa.column("project_id"), sa.column("week"),
    sa.column("rolled_at", sa.DateTime(timezone=True)))


def _retag(caps, band: str):
    """`caps` with H4 present exactly when the band is L. An unrecorded set stays unrecorded."""
    from app.services import harness

    if caps is None:
        return None
    out = [c for c in caps if c != "H4"]
    if band == "L":
        if "H4" in caps:
            return caps
        out = [c for c in out if c != harness.FAMILY_OTHER] + ["H4"]
    return out or [harness.FAMILY_OTHER]


def _bands(bind, table) -> dict:
    from app.services import harness

    return {row.id: harness.size_band(SimpleNamespace(touchpoints=row.touchpoints))
            for row in bind.execute(sa.select(table))}


def _apply(bind, table, row, values: dict, dry_run: bool) -> bool:
    changed = {k: v for k, v in values.items() if getattr(row, k) != v}
    if changed and not dry_run:
        bind.execute(table.update().where(table.c.id == row.id).values(**changed))
    return bool(changed)


def backfill(bind, *, dry_run: bool = False) -> int:
    items, pieces = _bands(bind, _items), _bands(bind, _pieces)
    changed = 0
    weeks: set[tuple[str, str]] = set()
    for row in bind.execute(sa.select(_telemetry)).all():
        band = pieces.get(row.piece_id) if row.piece_id else items.get(row.item_id)
        if band is None or row.size_band is None:
            continue
        if _apply(bind, _telemetry, row, {
                "size_band": band,
                "capabilities": _retag(row.capabilities, band),
                "capabilities_at_delegate": _retag(row.capabilities_at_delegate, band),
        }, dry_run):
            changed += 1
            if row.derived_at is not None:
                year, week, _ = row.derived_at.isocalendar()
                weeks.add((row.project_id, f"{year}-W{week:02d}"))
    for table, columns in ((_checks, ("size_band", "capabilities")),
                           (_delegations, ("capabilities_at_delegate",))):
        for row in bind.execute(sa.select(table)).all():
            band = items.get(row.item_id)
            if band is None:
                continue
            values = {c: band if c == "size_band" else _retag(getattr(row, c), band)
                      for c in columns if getattr(row, c) is not None}
            changed += _apply(bind, table, row, values, dry_run)
    if not dry_run:
        for project_id, week in sorted(weeks):
            bind.execute(_rollups.update().where(
                _rollups.c.project_id == project_id, _rollups.c.week == week,
            ).values(rolled_at=datetime(1970, 1, 1, tzinfo=timezone.utc)))
    return changed


def upgrade() -> None:
    backfill(op.get_bind())


def downgrade() -> None:
    # The old band cannot be told apart from the new one after the fact, and restoring it
    # would only need the old code to re-derive.
    pass
