"""GRPH-2987 (P146 "Agent and command line access", remainder): `get_flow` for 3,000 items
answers in time linear in the items (cost relative to a same-process baseline, GRPH-3225 —
never a wall-clock budget), and the statements it runs do not grow with the item count.

Counts are asserted as "does not grow", never as a number: the absolute count varies by
engine, the shape does not — the rule `tests/test_me_alerts_perf.py` pins. The seed is bulk
inserted so the fixture itself stays cheap; every item is its OWN row with its own stages,
so a per-item `db.get` cannot hide behind the session's identity map.
"""
from __future__ import annotations

import time
from datetime import timedelta

from sqlalchemy import event, func, select

from app.models import Event, FlowCiJob, FlowStage, Item, Prd
from app.services import flow_stages as fs
from tests.test_flow_api import END, START, _h, db  # noqa: F401  (db is a fixture)
from tests.test_flow_tool import _key, _mcp

BIG = 3000
KINDS = ("feature", "fix", "chore", "")


def _seed(db, n, start=0):
    """`n` items with stage time in the period: most merged, some still open, every fifth
    bounced, every seventh with a CI job. Numbers start far above anything the app issued."""
    base = (db.scalar(select(func.max(Item.number)).where(Item.project_id == "core")) or 0) + 1
    prd_base = (db.scalar(select(func.max(Prd.number)).where(Prd.project_id == "core")) or 0) + 1
    # One PRD per ten items, so distinct PRDs grow with the item count and a per-PRD key
    # lookup (`Item.prd_key` once per PRD) grows the count too.
    prds = [Prd(id=f"perf-prd-{i}", project_id="core", number=prd_base + (i - start) // 10,
                title=f"flow perf prd {i}") for i in range(start, start + n, 10)]
    db.add_all(prds)
    db.flush()
    items, stages, events, jobs = [], [], [], []
    for i in range(start, start + n):
        item_id = f"perf-{i}"
        t0 = _h(i % 120)
        merged = i % 4 != 3
        items.append(Item(id=item_id, project_id="core", number=base + i - start,
                          title=f"flow perf {i}", kind=KINDS[i % len(KINDS)],
                          prd_id=f"perf-prd-{i - i % 10}",
                          status="done" if merged else "in_progress"))
        stages += [
            FlowStage(project_id="core", item_id=item_id, stage=fs.READY,
                      started_at=t0, ended_at=t0 + timedelta(minutes=20)),
            FlowStage(project_id="core", item_id=item_id, stage=fs.BUILDING,
                      started_at=t0 + timedelta(minutes=20), ended_at=t0 + timedelta(hours=2)),
            FlowStage(project_id="core", item_id=item_id, stage=fs.REVIEWING,
                      started_at=t0 + timedelta(hours=2),
                      ended_at=t0 + timedelta(hours=3 + i % 5) if merged else None),
        ]
        if i % 5 == 0:
            events.append(Event(actor_type="system", surface="rest", action="bounce",
                                target_id=item_id, project_id="core",
                                ts=t0 + timedelta(hours=2)))
        if i % 7 == 0:
            jobs.append(FlowCiJob(project_id="core", item_id=item_id, head_commit=f"c{i}",
                                  run_key=f"r{i}", job_key="1", name="backend",
                                  queued_at=t0 + timedelta(hours=2),
                                  started_at=t0 + timedelta(hours=2, minutes=5),
                                  completed_at=t0 + timedelta(hours=2, minutes=30)))
    db.add_all(items)
    db.flush()
    db.add_all(stages + events + jobs)
    db.commit()


def _counted(db, fn):
    """The SELECTs `fn` ran, and what it returned. SELECTs only: what else a request emits
    (a PRAGMA on SQLite, transaction control on Postgres) is engine bookkeeping."""
    seen = []
    engine = db.get_bind()
    hook = lambda conn, cur, stmt, *a: seen.append(stmt)  # noqa: E731
    event.listen(engine, "before_cursor_execute", hook)
    try:
        out = fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return [s for s in seen if s.lstrip().upper().startswith("SELECT")], out


def _timed(fn) -> float:
    t = time.perf_counter()
    fn()
    return time.perf_counter() - t


def _call(client, key, end=END):
    out = _mcp(client, key, {"project_id": "core", "start": START.isoformat(),
                             "end": end.isoformat(), "compare": "previous"})
    assert "error" not in out, out
    assert out["result"].get("isError") is not True, out
    return out["result"]["structuredContent"]


def test_the_summary_for_3000_items_grows_linearly_and_its_statements_do_not_grow(
        client, auth, db):
    """The acceptance. Sabotage: read each item's bounce, CI job or PRD key one row at a time
    (a per-item `db.get` or lazy load in `flow.period`) and the big count outgrows the small
    one; make the summary quadratic in items and the cost ratio fails.

    Cost is asserted relative to a baseline measured in the same process (GRPH-3225), never
    as a wall-clock budget: a one-second budget failed at 1.03 s on a shared Postgres runner
    for a read that takes 0.2 s on an idle box. The baseline is the same read over a window
    holding half the items, timed interleaved with the full read so host load lands on both
    sides alike. A linear read costs at most twice its half (its fixed cost keeps it under);
    a quadratic one approaches four, so 2.5 leaves room for noise and none for n squared."""
    key = _key(client, auth)
    _seed(db, 30)
    _call(client, key)  # warm: first-call imports and caches are not the read's cost
    small, body = _counted(db, lambda: _call(client, key))
    assert body["item_count"] == 30

    _seed(db, BIG - 30, start=30)
    _call(client, key)
    big, body = _counted(db, lambda: _call(client, key))
    assert body["item_count"] == BIG, "the fixture must reach the size the acceptance names"
    assert body["headline"]["items_merged"] == BIG * 3 // 4
    assert len(body["available_filters"]["prds"]) == BIG // 10
    assert len(big) == len(small), (len(small), len(big))

    # Items start at `_h(i % 120)`; a window ending at hour 60 holds the first half of them.
    half_end = _h(60)
    half = _call(client, key, end=half_end)
    assert BIG * 0.45 <= half["item_count"] <= BIG * 0.55, half["item_count"]

    # Interleaved, fastest of five each: load only ever ADDS time, so the minimum is the
    # read's own cost, and alternating the two reads keeps a slow stretch from landing on one.
    full_t, half_t = [], []
    for _ in range(5):
        full_t.append(_timed(lambda: _call(client, key)))
        half_t.append(_timed(lambda: _call(client, key, end=half_end)))
    ratio = min(full_t) / min(half_t)
    assert ratio < 2.5, (
        f"get_flow over {BIG} items cost {ratio:.2f}x the read over {half['item_count']} "
        f"({min(full_t):.3f}s vs {min(half_t):.3f}s): a linear read is at most 2x")
