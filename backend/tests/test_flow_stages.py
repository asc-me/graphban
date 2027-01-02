"""The stage record (GRPH-2976, P146 "Stage record" part 1).

One row per stage an item passes through, written by one recorder that every status and
claim change reaches. Acceptance:

- one item driven through handout, claim, review, bounce, rework, sign-off and merge writes
  rows whose durations add up to ready-to-merged, and also reports handout-to-merged;
- a test lists every service that sets an item's status and fails if one does not reach the
  recorder;
- an expired claim closes `building` at the release; a repeated update writes no second row;
- the backfill writes rows marked derived, and a second run writes nothing new.
"""
from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import Agent, Event, FlowStage, Item
from app.services import fleet as fleet_svc
from app.services import flow_stages as fs
from app.services import items as items_svc
from tests.test_harness_telemetry import _agent, _item, _mcp, _ok, db, key, proj  # noqa: F401

APP = pathlib.Path(__file__).resolve().parents[1] / "app"


def _rows(db, item_id) -> list[FlowStage]:
    db.expire_all()
    return fs.rows_for(db, item_id)


def _stages(db, item_id) -> list[str]:
    return [r.stage for r in _rows(db, item_id)]


def _aware(dt):
    return fs._aware(dt)


# ---- 1: the whole walk adds up ---------------------------------------------------------------

def test_handout_claim_review_bounce_rework_signoff_merge_adds_up(client, key, db):
    """Sabotage: drop the `before_flush` listener and no row past `ready` is written."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "walk")
    _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap",
                                       "agent_id": planner}))
    child = _agent(client, key, "child", parent_agent_id=planner,
                   capabilities={"instance": "child"})
    assert items_svc.claim_item(db, item, child) is not None
    # A PR on the record, so a signed-off item waits to merge.
    _ok(_mcp(client, key, "update_item", {
        "id": item, "agent_id": child, "status": "review",
        "evidence": [{"kind": "url", "detail": "PR", "url": "https://github.com/o/r/pull/7"}]}))
    reviewer = _agent(client, key, "reviewer", capabilities={"instance": "rev"})
    assert _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer,
                                                  "wait_seconds": 0}))["claimed"]
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": "no tests"}))
    db.expire_all()
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": child, "status": "review"}))
    reviewer2 = _agent(client, key, "reviewer2", capabilities={"instance": "rev2"})
    assert _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer2,
                                                  "wait_seconds": 0}))["claimed"]
    _ok(_mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer2,
                                       "evidence": [{"kind": "note", "detail": "read it"}]}))
    assert _stages(db, item)[-1] == fs.WAITING_TO_MERGE
    # The merge lands as the Merger's receipt.
    it = db.get(Item, item)
    it.evidence = items_svc.append_evidence(it.evidence, [{
        "kind": "url", "detail": f"{fleet_svc.MERGE_RECEIPT_PREFIX} abc", "commit": "c" * 40,
        "url": "https://github.com/o/r/commit/ccc"}])
    db.commit()

    rows = _rows(db, item)
    assert [r.stage for r in rows] == [
        fs.READY, fs.STARTING, fs.BUILDING, fs.WAITING_FOR_REVIEW, fs.REVIEWING,
        fs.WAITING_FOR_REWORK, fs.BUILDING, fs.WAITING_FOR_REVIEW, fs.REVIEWING,
        fs.WAITING_TO_MERGE]
    assert all(r.ended_at is not None for r in rows)
    assert not any(r.derived for r in rows)
    # One stage at a time: each row starts where the one before ended.
    for a, b in zip(rows, rows[1:]):
        assert _aware(a.ended_at) == _aware(b.started_at)
    summed = sum(((_aware(r.ended_at) - _aware(r.started_at)) for r in rows), timedelta())
    total = _aware(rows[-1].ended_at) - _aware(rows[0].started_at)
    assert summed == total

    tl = fs.item_timeline(db, db.get(Item, item))
    assert tl["ready_to_merged_hours"] == pytest.approx(total.total_seconds() / 3600)
    handout = _aware(rows[-1].ended_at) - _aware(rows[0].ended_at)
    assert tl["handout_to_merged_hours"] == pytest.approx(handout.total_seconds() / 3600)


def test_a_direct_claim_has_no_starting_stage(client, key, db):
    agent = _agent(client, key, "direct")
    item = _item(client, key, "direct")
    assert items_svc.claim_item(db, item, agent) is not None
    assert _stages(db, item) == [fs.READY, fs.BUILDING]


# ---- 1b: the handout (GRPH-2977) -------------------------------------------------------------

def _review_sign_off_merge(client, key, db, item, builder):
    """Review, sign off and land the merge, so every stage row is closed."""
    _ok(_mcp(client, key, "update_item", {
        "id": item, "agent_id": builder, "status": "review",
        "evidence": [{"kind": "url", "detail": "PR", "url": "https://github.com/o/r/pull/8"}]}))
    reviewer = _agent(client, key, f"rev-{item}", capabilities={"instance": f"rev-{item}"})
    assert _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer,
                                                  "wait_seconds": 0}))["claimed"]
    _ok(_mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer,
                                       "evidence": [{"kind": "note", "detail": "read it"}]}))
    it = db.get(Item, item)
    db.refresh(it)
    it.evidence = items_svc.append_evidence(it.evidence, [{
        "kind": "url", "detail": f"{fleet_svc.MERGE_RECEIPT_PREFIX} abc", "commit": "d" * 40,
        "url": "https://github.com/o/r/commit/ddd"}])
    db.commit()


def test_a_handed_out_item_has_a_starting_stage_and_its_handout_is_the_handout(
        client, key, db):
    """Handed out, then claimed: `starting` sits between ready and building, and handout to
    merged runs from the start of `starting`, not from the claim. Sabotage: make
    `handout_of` pick the first `building` row and the handout moves to the claim."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "handed out")
    _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap",
                                       "agent_id": planner}))
    child = _agent(client, key, "child", parent_agent_id=planner,
                   capabilities={"instance": "child"})
    assert items_svc.claim_item(db, item, child) is not None
    _review_sign_off_merge(client, key, db, item, child)

    rows = _rows(db, item)
    assert [r.stage for r in rows] == [fs.READY, fs.STARTING, fs.BUILDING,
                                       fs.WAITING_FOR_REVIEW, fs.REVIEWING,
                                       fs.WAITING_TO_MERGE]
    assert all(r.ended_at is not None for r in rows)
    starting = rows[1]
    assert _aware(starting.ended_at) == _aware(rows[2].started_at)
    tl = fs.item_timeline(db, db.get(Item, item))
    assert tl["handout_at"] == _aware(starting.started_at).isoformat()
    want = _aware(rows[-1].ended_at) - _aware(starting.started_at)
    assert tl["handout_to_merged_hours"] == pytest.approx(want.total_seconds() / 3600)
    # The total still runs from ready, and time spent ready is its own stage.
    whole = _aware(rows[-1].ended_at) - _aware(rows[0].started_at)
    assert tl["ready_to_merged_hours"] == pytest.approx(whole.total_seconds() / 3600)


def test_a_direct_claim_has_its_handout_at_the_claim(client, key, db):
    """No starting stage, and the handout is the claim: the start of `building`."""
    agent = _agent(client, key, "direct2", capabilities={"instance": "direct2"})
    item = _item(client, key, "direct handout")
    assert items_svc.claim_item(db, item, agent) is not None
    _review_sign_off_merge(client, key, db, item, agent)

    rows = _rows(db, item)
    assert fs.STARTING not in [r.stage for r in rows]
    building = next(r for r in rows if r.stage == fs.BUILDING)
    tl = fs.item_timeline(db, db.get(Item, item))
    assert tl["handout_at"] == _aware(building.started_at).isoformat()
    want = _aware(rows[-1].ended_at) - _aware(building.started_at)
    assert tl["handout_to_merged_hours"] == pytest.approx(want.total_seconds() / 3600)


def test_a_seat_bound_to_the_item_is_a_handout(client, key, db):
    """A drain that mints a seat bound to the item, with no delegation, has handed it out:
    `starting` opens at the mint and closes at the bound claim. Sabotage: drop the Enrolment
    check from `_handed_out` and the rows go ready -> building."""
    planner = _agent(client, key, "seat-minter")
    item = _item(client, key, "bound seat")
    it = db.get(Item, item)
    _, code = fleet_svc.issue_enrolment(db, project_id=it.project_id, role="worker",
                                        minted_by=planner, item_id=item)
    assert _stages(db, item) == [fs.READY, fs.STARTING]
    reg = _ok(_mcp(client, key, "register_agent", {
        "label": "seated", "branch": "gb/seat", "enrolment_code": code,
        "capabilities": {"instance": "seated"}}))
    assert reg["assigned"]["state"] == "claimed"
    rows = _rows(db, item)
    assert [r.stage for r in rows] == [fs.READY, fs.STARTING, fs.BUILDING]
    assert fs.handout_of(rows) == _aware(rows[1].started_at)


def test_a_revoked_seat_returns_the_item_to_ready(client, key, db):
    planner = _agent(client, key, "seat-revoker")
    item = _item(client, key, "revoked seat")
    it = db.get(Item, item)
    seat, _ = fleet_svc.issue_enrolment(db, project_id=it.project_id, role="worker",
                                        minted_by=planner, item_id=item)
    seat.revoked = True
    db.commit()
    assert _stages(db, item) == [fs.READY, fs.STARTING, fs.READY]


def test_a_block_before_the_handout_does_not_move_it(client, key, db):
    """Ready -> blocked -> ready -> claimed: the handout is the claim, not the block."""
    agent = _agent(client, key, "after-block")
    item = _item(client, key, "blocked first")
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "blocked",
                                          "blocker": "needs a person to rotate the token"}))
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "next"}))
    db.expire_all()
    assert items_svc.claim_item(db, item, agent) is not None
    rows = _rows(db, item)
    assert [r.stage for r in rows] == [fs.READY, fs.BLOCKED, fs.READY, fs.BUILDING]
    assert fs.handout_of(rows) == _aware(rows[3].started_at)


def test_an_item_never_handed_out_has_no_handout(client, key, db):
    item = _item(client, key, "never handed out")
    rows = _rows(db, item)
    assert [r.stage for r in rows] == [fs.READY]
    tl = fs.item_timeline(db, db.get(Item, item))
    assert tl["handout_at"] is None and tl["handout_to_merged_hours"] is None


def test_claim_next_raw_update_reaches_the_recorder(client, key, db):
    """`_try_claim` is a raw UPDATE that never flushes the item. Sabotage: remove its
    `flow_stages_svc.record` call and the claim writes no `building` row."""
    agent = _agent(client, key, "next-claimer")
    item = _item(client, key, "via claim_next")
    got = items_svc.claim_next(db, agent_id=agent, project_id=db.get(Item, item).project_id)
    assert got is not None and got.id == item
    assert _stages(db, item) == [fs.READY, fs.BUILDING]
    assert _rows(db, item)[-1].ended_at is None


# ---- 2: every service that sets an item's status reaches the recorder -------------------------

#: Every module under app/ that writes an item's status or claim, and how that write reaches
#: the recorder. "flush" is the session hook: the module writes through the ORM, and no ORM
#: write reaches the database without flushing. A module that starts writing item state and is
#: not listed here fails `test_every_status_writer_is_listed`: say how it reaches the recorder.
STATUS_WRITERS = {
    "app/mcp_server.py": "flush",
    "app/services/assistant_approval.py": "flush",
    "app/services/bench.py": "writes BenchRequest.status; does not write Item.status",
    "app/services/ci_pull.py": "flush",
    "app/services/contributions.py": "writes Contribution.status for its own request state; does not write Item.status",
    "app/services/delegation.py": "flush",
    "app/services/design_sets.py": "flush",
    "app/services/documents.py": "writes Document.status for a system-spec idea, draft or lock; does not write Item.status",
    "app/services/fleet.py": "flush",
    "app/services/gitops.py": "flush",
    "app/services/harness.py": "flush",
    "app/services/items.py": "flush + explicit record() after the raw claim UPDATE",
    "app/services/memory.py": "flush",
    "app/services/outside_review.py": "flush",
    "app/services/pr_verdict.py": "flush",
    "app/services/prds.py": "flush",
    "app/services/project_sync_proposals.py": "flush",
    "app/services/requests.py": "flush",
    "app/services/rule_proposals.py": "flush",
    "app/services/waits.py": "flush",
}

#: Raw `update(Item)` statements skip the flush. Each one either calls the recorder in the same
#: function or is listed here with why it cannot move an item's stage.
RAW_UPDATE_EXEMPT = {
    ("app/services/fleet.py", "_record_lease"):
        "heartbeat: writes claimed_at, updated_at, a committed-on note and head_commit only",
    ("app/services/items.py", "lock_review_row"):
        "takes SQLite's writer lock by writing review_takes back to itself; "
        "changes no status or holder",
}
_WATCHED_ATTRS = {"status", "claimed_by", "review_claimed_by"}


def _modules():
    for p in sorted(APP.rglob("*.py")):
        rel = "app/" + str(p.relative_to(APP))
        yield rel, ast.parse(p.read_text())


def _imports_item(tree) -> bool:
    return any(isinstance(n, ast.ImportFrom) and (n.module or "").startswith("app.models")
               and any(a.name == "Item" for a in n.names) for n in ast.walk(tree))


def test_every_status_writer_is_listed():
    found = set()
    for rel, tree in _modules():
        if not _imports_item(tree):
            continue
        for n in ast.walk(tree):
            targets = n.targets if isinstance(n, ast.Assign) else (
                [n.target] if isinstance(n, (ast.AugAssign, ast.AnnAssign)) else [])
            if any(isinstance(t, ast.Attribute) and t.attr in _WATCHED_ATTRS for t in targets):
                found.add(rel)
                break
    assert found, "the scan found no writer at all: it is broken, not clean"
    assert found == set(STATUS_WRITERS), (
        f"unlisted: {sorted(found - set(STATUS_WRITERS))}; "
        f"listed but gone: {sorted(set(STATUS_WRITERS) - found)}")


def test_every_raw_item_update_calls_the_recorder():
    raw = []
    for rel, tree in _modules():
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
            updates_item = any(
                isinstance(c.func, ast.Name) and c.func.id == "update"
                and c.args and isinstance(c.args[0], ast.Name) and c.args[0].id == "Item"
                for c in calls)
            if not updates_item:
                continue
            raw.append((rel, fn.name))
            records = any(isinstance(c.func, ast.Attribute) and c.func.attr == "record"
                          and isinstance(c.func.value, ast.Name)
                          and c.func.value.id in ("flow_stages_svc", "flow_stages", "fs")
                          for c in calls)
            assert records or (rel, fn.name) in RAW_UPDATE_EXEMPT, (
                f"{rel}:{fn.name} updates items with a raw statement and never calls "
                f"flow_stages.record: the flush hook cannot see it")
    assert ("app/services/items.py", "_try_claim") in raw, "the scan missed the known raw claim"


def test_a_new_orm_path_reaches_the_recorder_without_a_call_of_its_own(client, key, db):
    """What makes the list above safe: a write the recorder has never heard of is recorded."""
    item = _item(client, key, "new path")
    it = db.get(Item, item)
    it.status = "blocked"
    db.commit()
    assert _stages(db, item) == [fs.READY, fs.BLOCKED]


@pytest.mark.parametrize("path", ["update_item", "release_item", "bounce", "sign_off",
                                  "claim_review", "requeue_offline"])
def test_each_status_service_reaches_the_recorder(client, key, db, monkeypatch, path):
    """Drive each service; the recorder must be called for the item. Sabotage: unhook the
    listener and every case fails."""
    worker = _agent(client, key, f"w-{path}", capabilities={"instance": f"w-{path}"})
    item = _item(client, key, f"svc {path}")
    assert items_svc.claim_item(db, item, worker) is not None
    if path in ("bounce", "sign_off", "claim_review"):
        # A PR on the record: the review queue hands out only published work.
        _ok(_mcp(client, key, "update_item", {
            "id": item, "agent_id": worker, "status": "review",
            "evidence": [{"kind": "url", "detail": "PR",
                          "url": "https://github.com/o/r/pull/1"}]}))
    seen: list[str] = []
    real = fs.record

    def spy(session, it, **kw):
        seen.append(it.id)
        return real(session, it, **kw)

    monkeypatch.setattr(fs, "record", spy)
    reviewer = _agent(client, key, f"r-{path}", capabilities={"instance": f"r-{path}"})
    if path == "update_item":
        _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": worker,
                                              "status": "review"}))
    elif path == "release_item":
        _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": worker}))
    elif path == "bounce":
        _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": "x"}))
    elif path == "sign_off":
        _ok(_mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer,
                                           "evidence": [{"kind": "note", "detail": "ok"}]}))
    elif path == "claim_review":
        got = _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer,
                                                     "wait_seconds": 0}))
        assert got["claimed"], got
    elif path == "requeue_offline":
        _expire(db, item, worker)
        assert item in fleet_svc.requeue_offline_items(db)
    assert item in seen


# ---- 3: expiry and idempotence ----------------------------------------------------------------

def _expire(db, item_id, agent_id):
    long_ago = datetime.now(timezone.utc) - timedelta(hours=3)
    db.expire_all()
    it = db.get(Item, item_id)
    it.claimed_at = long_ago
    ag = db.get(Agent, agent_id)
    ag.last_seen_at = long_ago
    db.commit()


def test_an_expired_claim_closes_building_at_the_release(client, key, db):
    worker = _agent(client, key, "dies")
    item = _item(client, key, "expires")
    assert items_svc.claim_item(db, item, worker) is not None
    building = _rows(db, item)[-1]
    assert building.stage == fs.BUILDING and building.ended_at is None
    _expire(db, item, worker)
    before = datetime.now(timezone.utc)
    assert item in fleet_svc.requeue_offline_items(db)
    after = datetime.now(timezone.utc)

    rows = _rows(db, item)
    closed = next(r for r in rows if r.id == building.id)
    # At the release, not at the claim and not at the lease's end.
    assert before <= _aware(closed.ended_at) <= after
    assert rows[-1].stage == fs.WAITING_FOR_REWORK and rows[-1].ended_at is None


def test_a_repeated_update_to_the_same_stage_writes_no_second_row(client, key, db):
    worker = _agent(client, key, "repeat")
    item = _item(client, key, "repeat")
    assert items_svc.claim_item(db, item, worker) is not None
    n = len(_rows(db, item))
    for _ in range(3):
        _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": worker,
                                              "status": "in_progress"}))
        fs.record(db, db.get(Item, item))
        db.commit()
    assert len(_rows(db, item)) == n
    # A field the stage does not depend on is not a new row either.
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": worker,
                                          "evidence": [{"kind": "note", "detail": "x"}]}))
    assert len(_rows(db, item)) == n


# ---- 4: backfill ------------------------------------------------------------------------------

def _event(db, item, action, ts, **meta):
    db.add(Event(ts=ts, actor_type="apikey", surface="mcp", action=action, target_type="item",
                 target_id=item.id, project_id=item.project_id, meta=meta or None))


def test_backfill_writes_derived_rows_once(client, key, db):
    old = _item(client, key, "history")
    it = db.get(Item, old)
    # History older than the recorder: no rows of its own.
    db.query(FlowStage).filter(FlowStage.item_id == old).delete()
    it.status = "done"
    db.commit()
    db.query(FlowStage).filter(FlowStage.item_id == old).delete()
    db.commit()
    t0 = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    _event(db, it, "claim_next", t0)
    _event(db, it, "update_item", t0 + timedelta(hours=1), status="review")
    _event(db, it, "claim_review", t0 + timedelta(hours=2))
    _event(db, it, "bounce", t0 + timedelta(hours=3))
    _event(db, it, "claim_next", t0 + timedelta(hours=4))
    _event(db, it, "update_item", t0 + timedelta(hours=5), status="review")
    _event(db, it, "sign_off", t0 + timedelta(hours=6))
    db.commit()

    written = fs.backfill(db, project_id=it.project_id)
    rows = _rows(db, old)
    assert written == len(rows) == 6
    assert all(r.derived for r in rows)
    assert [r.stage for r in rows] == [
        fs.BUILDING, fs.WAITING_FOR_REVIEW, fs.REVIEWING, fs.WAITING_FOR_REWORK,
        fs.BUILDING, fs.WAITING_FOR_REVIEW]
    # No PR on the record: the sign-off ends the flow.
    assert _aware(rows[-1].ended_at) == t0 + timedelta(hours=6)

    assert fs.backfill(db, project_id=it.project_id) == 0
    assert len(_rows(db, old)) == 6


def test_backfill_stops_where_the_live_record_starts(client, key, db):
    item = _item(client, key, "live")
    live_start = _aware(_rows(db, item)[0].started_at)
    it = db.get(Item, item)
    _event(db, it, "delegate", live_start - timedelta(hours=2))
    _event(db, it, "claim_next", live_start + timedelta(minutes=1))
    db.commit()
    fs.backfill(db, project_id=it.project_id)
    rows = _rows(db, item)
    derived = [r for r in rows if r.derived]
    assert [r.stage for r in derived] == [fs.STARTING]
    assert _aware(derived[0].ended_at) == live_start
    assert [r.stage for r in rows if not r.derived] == [fs.READY]


# ---- retention (GRPH-2978) ---------------------------------------------------------------

def _closed_row(db, item, stage, start, end, derived=False):
    db.add(FlowStage(project_id=item.project_id, item_id=item.id, stage=stage,
                     started_at=start, ended_at=end, derived=derived))


def test_retention_is_180_days_by_default():
    from app.config import Settings

    assert Settings.model_fields["flow_stage_retention_days"].default == 180


def test_rows_past_retention_are_deleted_and_their_period_is_not_measured(
        client, key, db, monkeypatch):
    monkeypatch.setattr(fs.settings, "flow_stage_retention_days", 180)
    now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
    it = db.get(Item, _item(client, key, "old work"))
    old = now - timedelta(days=200)
    recent = now - timedelta(days=10)
    _closed_row(db, it, fs.BUILDING, old, old + timedelta(hours=2))
    _closed_row(db, it, fs.REVIEWING, recent, recent + timedelta(hours=1))
    # Started before the cutoff but ended after it: still covers measured time, kept.
    _closed_row(db, it, fs.BLOCKED, now - timedelta(days=181), now - timedelta(days=179))
    # The event log reaches back past the purged row. Without this the purged row is the
    # project's earliest, the log's own start hides the purge horizon, and the checks below
    # pass whether or not the horizon is read.
    _event(db, it, "create_item", now - timedelta(days=300))
    db.commit()
    assert fs.coverage(db, it.project_id, old, old + timedelta(days=1), now=now)["measured"] \
        is False  # past the setting's cutoff, even before the purge runs

    assert fs.purge_expired(db, now=now) == 1
    kept = [(r.stage, _aware(r.started_at)) for r in _rows(db, it.id)]
    assert (fs.BUILDING, old) not in kept
    assert (fs.REVIEWING, recent) in kept
    # An open row is never purged, however old it is.
    assert any(r.ended_at is None for r in _rows(db, it.id))

    gone = fs.coverage(db, it.project_id, old, old + timedelta(days=1), now=now)
    assert gone["measured"] is False and gone["reason"] == "retention"
    here = fs.coverage(db, it.project_id, recent, recent + timedelta(days=1), now=now)
    assert here["measured"] is True and here["reason"] is None

    # Raising the setting afterwards does not bring the purged period back as measured.
    # The setting's own cutoff (365 days) is now before `old` and so is the log's start, so
    # only the horizon the purge recorded can say this.
    monkeypatch.setattr(fs.settings, "flow_stage_retention_days", 365)
    raised = fs.coverage(db, it.project_id, old, now=now)
    assert raised["measured"] is False and raised["reason"] == "retention"
    assert raised["measured_from"] == (now - timedelta(days=180)).isoformat()
    assert db.scalars(select(Event).where(Event.action == fs.PURGED)).first() is not None


def test_retention_zero_keeps_everything(client, key, db, monkeypatch):
    monkeypatch.setattr(fs.settings, "flow_stage_retention_days", 0)
    it = db.get(Item, _item(client, key, "kept"))
    long_ago = datetime(2020, 1, 1, tzinfo=timezone.utc)
    _closed_row(db, it, fs.BUILDING, long_ago, long_ago + timedelta(hours=1))
    db.commit()
    assert fs.purge_expired(db) == 0
    assert any(_aware(r.started_at) == long_ago for r in _rows(db, it.id))


def test_a_period_the_log_does_not_cover_is_not_measured(client, key, db, monkeypatch):
    monkeypatch.setattr(fs.settings, "flow_stage_retention_days", 0)
    it = db.get(Item, _item(client, key, "fresh"))
    first = min(_aware(t) for t in db.scalars(
        select(Event.ts).where(Event.project_id == it.project_id)).all())
    before = fs.coverage(db, it.project_id, first - timedelta(days=3))
    assert before["measured"] is False and before["reason"] == "log"
    assert fs.coverage(db, it.project_id, first)["measured"] is True


def _upgraded_box(client, key, db):
    """An item with five-day-old history in the log, no stage rows, and no backfill marker:
    a box that has just been upgraded to the release with the recorder."""
    it = db.get(Item, _item(client, key, "before the recorder"))
    it.status = "done"
    db.commit()
    db.query(FlowStage).delete()
    db.query(Event).filter(Event.action == fs.BACKFILLED).delete()
    t0 = datetime.now(timezone.utc) - timedelta(days=5)
    _event(db, it, "claim_next", t0)
    _event(db, it, "update_item", t0 + timedelta(hours=1), status="review")
    _event(db, it, "sign_off", t0 + timedelta(hours=2))
    db.commit()
    return it, t0


def _boot():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app):
        pass


def test_boot_backfills_history_once(client, key, db, monkeypatch):
    it, t0 = _upgraded_box(client, key, db)
    before = fs.coverage(db, it.project_id, t0, t0 + timedelta(days=1))
    assert before["measured"] is False and before["reason"] == "backfill"
    db.rollback()

    _boot()
    db.expire_all()
    rows = _rows(db, it.id)
    assert [(r.stage, r.derived) for r in rows] == [
        (fs.BUILDING, True), (fs.WAITING_FOR_REVIEW, True)]
    after = fs.coverage(db, it.project_id, t0, t0 + timedelta(days=1))
    assert after["measured"] is True and after["reason"] is None
    db.rollback()

    # A later boot finds the marker and does not read the log again.
    calls = []
    monkeypatch.setattr(fs, "backfill", lambda *a, **k: calls.append(1) or 0)
    _boot()
    assert calls == []
    assert len(db.scalars(select(Event).where(Event.action == fs.BACKFILLED)).all()) == 1


def test_a_failed_backfill_does_not_stop_boot_or_the_purge_and_is_retried(
        client, key, db, monkeypatch):
    monkeypatch.setattr(fs.settings, "flow_stage_retention_days", 180)
    it, t0 = _upgraded_box(client, key, db)
    long_ago = datetime.now(timezone.utc) - timedelta(days=400)
    _closed_row(db, it, fs.BUILDING, long_ago, long_ago + timedelta(hours=1))
    db.commit()

    def broken(*_a, **_k):
        raise RuntimeError("log unreadable")

    with monkeypatch.context() as m:
        m.setattr(fs, "backfill", broken)
        _boot()
    db.expire_all()
    assert _rows(db, it.id) == []  # the purge still ran
    assert fs.backfill_complete(db) is False
    assert fs.coverage(db, it.project_id, t0)["reason"] == "backfill"
    db.rollback()

    _boot()
    db.expire_all()
    assert len(_rows(db, it.id)) == 2 and fs.backfill_complete(db) is True


def test_before_the_backfill_only_time_from_the_first_live_row_is_measured(client, key, db):
    it, t0 = _upgraded_box(client, key, db)
    live = t0 + timedelta(days=3)
    # What an unfinished run left behind must not stand for the items it never reached.
    _closed_row(db, it, fs.BUILDING, t0, t0 + timedelta(hours=1), derived=True)
    _closed_row(db, it, fs.REVIEWING, live, live + timedelta(hours=1))
    db.commit()
    early = fs.coverage(db, it.project_id, t0 + timedelta(days=1))
    assert early["measured"] is False and early["reason"] == "backfill"
    assert early["measured_from"] == live.isoformat()
    assert fs.coverage(db, it.project_id, live)["measured"] is True


def _log_reads(db, run) -> list[tuple[str, list[str]]]:
    """(sql, result column names) of every statement `run` sends that reads item history from
    `events`. The purge-horizon lookup reads the log by its own action and names no target."""
    from sqlalchemy import event as sa_event

    seen = []

    def note(_c, cur, sql, *_a):
        if "FROM events" in sql and "target_id" in sql:
            seen.append((sql, [d[0] for d in cur.description]))

    sa_event.listen(db.get_bind(), "after_cursor_execute", note)
    try:
        run()
    finally:
        sa_event.remove(db.get_bind(), "after_cursor_execute", note)
    return seen


def test_backfill_reads_the_log_once_however_many_chunks(client, key, db, monkeypatch):
    """`events.target_id` has no index: a read per chunk is a full scan per chunk, at boot.
    Sabotage: move the `_read_log` call into the chunk loop."""
    it, t0 = _upgraded_box(client, key, db)
    more = [_item(client, key, f"more {n}") for n in range(4)]
    db.query(FlowStage).delete()
    for item in more:
        _event(db, db.get(Item, item), "claim_next", t0)
    db.commit()
    chunks = []
    real = fs._backfill_chunk
    monkeypatch.setattr(fs, "_backfill_chunk",
                        lambda db, ids, *a: chunks.append(len(ids)) or real(db, ids, *a))

    counts = {}
    for size in (500, 1):
        monkeypatch.setattr(fs, "_CHUNK", size)
        chunks.clear()
        reads = _log_reads(db, lambda: fs.backfill(db))
        counts[size] = (len(chunks), len(reads))
        assert len(_rows(db, it.id)) == 2
        assert all(len(_rows(db, item)) == 1 for item in more)
        db.query(FlowStage).delete()
        db.commit()
    assert counts == {500: (1, 1), 1: (5, 1)}


def test_backfill_does_not_load_event_meta(client, key, db):
    """`meta` holds an item's whole evidence on every row: gigabytes on a busy box.
    Sabotage: select `Event.meta` beside the status."""
    _upgraded_box(client, key, db)
    reads = _log_reads(db, lambda: fs.backfill(db))
    assert [cols for _sql, cols in reads] == [["target_id", "ts", "action", "status"]]


def test_backfill_filters_the_log_in_the_database(client, key, db, monkeypatch):
    """Sabotage: drop the `where` from `_read_log`."""
    it, t0 = _upgraded_box(client, key, db)
    _event(db, it, "heartbeat", t0 + timedelta(minutes=5), status="in_progress")
    _event(db, it, "update_item", t0 + timedelta(minutes=6), status="backlog")
    _event(db, it, "update_item", t0 + timedelta(minutes=7))
    db.commit()
    seen = []
    real = fs._event_stage
    monkeypatch.setattr(fs, "_event_stage",
                        lambda action, status: seen.append((action, status)) or real(action, status))
    fs.backfill(db, project_id=it.project_id)
    mine = [s for s in seen if s[0] in ("heartbeat", "update_item")]
    assert mine == [("update_item", "review")]


def test_backfill_reads_a_status_from_any_shape_of_meta(client, key, db):
    """A release with no status is a return to ready, whatever its meta is; a receipt holding
    an escape Postgres cannot decode does not cost the box its history. Sabotage: read
    `Event.meta["status"]` on Postgres without neutralising the escapes."""
    it, t0 = _upgraded_box(client, key, db)
    db.query(Event).filter(Event.target_id == it.id).delete()
    hour = timedelta(hours=1)
    _event(db, it, "claim_next", t0)
    _event(db, it, "update_item", t0 + hour, status="review",
           evidence=[{"detail": "nul \x00, half a pair \ud83d, a path C:\\u0000"}])
    for n, meta in enumerate((None, ["status"], "review", 5, {"status": None})):
        _event(db, it, "claim_next", t0 + (2 + 2 * n) * hour)
        db.add(Event(ts=t0 + (3 + 2 * n) * hour, actor_type="apikey", surface="mcp",
                     action="release_item", target_id=it.id, project_id=it.project_id,
                     meta=meta))
    _event(db, it, "update_item", t0 + 20 * hour, status="done")
    db.commit()
    fs.backfill(db, project_id=it.project_id)
    assert _stages(db, it.id) == [
        fs.BUILDING, fs.WAITING_FOR_REVIEW, *[fs.BUILDING, fs.WAITING_FOR_REWORK] * 5]
    assert _aware(_rows(db, it.id)[-1].ended_at) == t0 + 20 * hour


def test_backfill_finds_history_logged_under_a_tag_the_project_no_longer_holds(client, key, db):
    """The log carries the key of the day; a miss here would read as measured with no rows.
    Sabotage: match only the stored id."""
    from app.models import Project, ProjectTagHistory

    it, t0 = _upgraded_box(client, key, db)
    db.query(Event).filter(Event.target_id == it.id).delete()
    project = db.get(Project, it.project_id)
    db.add(ProjectTagHistory(tag="OLDTAG", project_id=project.id))
    project.tag = "NEWTAG"
    db.commit()
    for n, (ref, action) in enumerate(((f"OLDTAG-{it.number}", "claim_next"),
                                       (f"NEWTAG-{it.number}", "claim_review"),
                                       (it.id, "sign_off"))):
        db.add(Event(ts=t0 + timedelta(hours=n), actor_type="apikey", surface="mcp",
                     action=action, target_id=ref, project_id=it.project_id))
    db.commit()
    fs.backfill(db, project_id=it.project_id)
    assert _stages(db, it.id) == [fs.BUILDING, fs.REVIEWING]


def test_backfill_does_not_restore_rows_past_retention(client, key, db, monkeypatch):
    monkeypatch.setattr(fs.settings, "flow_stage_retention_days", 180)
    it = db.get(Item, _item(client, key, "ancient"))
    db.query(FlowStage).filter(FlowStage.item_id == it.id).delete()
    it.status = "done"
    db.commit()
    db.query(FlowStage).filter(FlowStage.item_id == it.id).delete()
    db.commit()
    t0 = datetime.now(timezone.utc) - timedelta(days=400)
    _event(db, it, "claim_next", t0)
    _event(db, it, "update_item", t0 + timedelta(hours=1), status="review")
    _event(db, it, "sign_off", t0 + timedelta(hours=2))
    db.commit()
    assert fs.backfill(db, project_id=it.project_id) == 0
    assert _rows(db, it.id) == []


# ---- the review listing says when a row entered review (GRPH-2955) ----------------------------

def _review_row(client, key, item) -> dict:
    """The row the drain's own review listing carries: the same call, the same arguments."""
    got = _ok(_mcp(client, key, "search_items", {"status": "review", "fields": "full",
                                                 "limit": 10_000}))
    return next(r for r in got["results"] if r["id"] == item)


def test_the_review_listing_carries_when_the_row_entered_review(client, key, db):
    """Sabotage: return the LAST review row's start from `review_since` and the reviewer's
    claim restarts the age. Return `claimed_at` and the first assert has "" to compare."""
    builder = _agent(client, key, "builder", capabilities={"instance": "b"})
    item = _item(client, key, "aged")
    assert items_svc.claim_item(db, item, builder) is not None
    _ok(_mcp(client, key, "update_item", {
        "id": item, "agent_id": builder, "status": "review",
        "evidence": [{"kind": "url", "detail": "PR", "url": "https://github.com/o/r/pull/7"}]}))
    # Backdated, so a later write that restarted the stay could not land on the same second.
    for stage in _rows(db, item):
        stage.started_at = _aware(stage.started_at) - timedelta(hours=3)
        stage.ended_at = _aware(stage.ended_at) - timedelta(hours=3) if stage.ended_at else None
    db.commit()
    entered = next(r for r in _rows(db, item) if r.stage == fs.WAITING_FOR_REVIEW)
    want = int(_aware(entered.started_at).timestamp())

    row = _review_row(client, key, item)
    assert row["review_since"] == want
    # The build lease stamp is not this time: it is what the listing sent before, and it
    # is empty or moving on a row in review.
    assert row["claimed_at"] != want

    # A reviewer taking the row moves it to `reviewing`. The stay in review did not restart.
    reviewer = _agent(client, key, "reviewer", capabilities={"instance": "r"})
    assert _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer,
                                                  "wait_seconds": 0}))["claimed"]
    assert _stages(db, item)[-1] == fs.REVIEWING
    assert _review_row(client, key, item)["review_since"] == want

    # A bounce and a rebuild is a new stay: the age starts again from the new entry.
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": "no tests"}))
    db.expire_all()
    assert "review_since" not in items_svc.item_dict(db.get(Item, item))
    assert items_svc.claim_item(db, item, builder) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": builder, "status": "review"}))
    again = _review_row(client, key, item)["review_since"]
    assert again > want
    assert again == int(_aware(_rows(db, item)[-1].started_at).timestamp())


def test_a_review_row_the_record_never_saw_enter_has_no_age(client, key, db):
    """A row in review from before the recorder existed. Its age is absent, never zero."""
    builder = _agent(client, key, "builder", capabilities={"instance": "b"})
    item = _item(client, key, "old")
    assert items_svc.claim_item(db, item, builder) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": builder, "status": "review"}))
    for row in _rows(db, item):
        db.delete(row)
    db.commit()
    assert "review_since" not in _review_row(client, key, item)


def test_the_review_listing_reads_every_rows_age_in_one_statement(client, key, db):
    """Sabotage: drop `batched_review_since` from `items.batched_row_lookups` and the page
    reads the stage record once per row."""
    from sqlalchemy import event

    builder = _agent(client, key, "builder", capabilities={"instance": "b"})

    def stage_reads(rows: int) -> int:
        for n in range(rows):
            item = _item(client, key, f"row-{rows}-{n}")
            assert items_svc.claim_item(db, item, builder) is not None
            _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": builder,
                                                  "status": "review"}))
        seen = []

        def hit(_conn, _cursor, statement, *_rest):
            if "flow_stages" in statement and statement.lstrip().upper().startswith("SELECT"):
                seen.append(statement)

        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", hit)
        try:
            got = _ok(_mcp(client, key, "search_items", {"status": "review", "fields": "full",
                                                         "limit": 10_000}))
        finally:
            event.remove(engine, "before_cursor_execute", hit)
        assert all("review_since" in r for r in got["results"])
        return len(seen)

    assert stage_reads(2) == stage_reads(5) == 1


# ---- GRPH-3035: a PR merged outside the drain ----------------------------------------------

def test_a_forge_note_ends_the_merge_wait_at_github_s_time_not_at_the_write(client, key, db):
    item = _item(client, key, "merged by a person")
    it = db.get(Item, item)
    it.status = "done"
    it.github_url = "https://github.com/o/r/pull/77"
    db.commit()
    assert _stages(db, item)[-1] == fs.WAITING_TO_MERGE
    open_row = _rows(db, item)[-1]
    open_row.started_at = datetime(2026, 12, 20, 9, tzinfo=timezone.utc)
    db.commit()
    merged = datetime(2026, 12, 21, 9, tzinfo=timezone.utc)
    it = db.get(Item, item)
    it.evidence = items_svc.append_evidence(it.evidence, [{
        "kind": "note", "detail": fs.forge_note("77", fs.FORGE_MERGED, merged)}])
    db.commit()
    w2m = [r for r in _rows(db, item) if r.stage == fs.WAITING_TO_MERGE]
    assert [_aware(r.ended_at) for r in w2m] == [merged]
    assert fs.stage_for(db, db.get(Item, item)) is None
    assert not fleet_svc.merge_landed(db.get(Item, item))


def test_the_forge_time_is_never_before_the_wait_started(client, key, db):
    item = _item(client, key, "merged before signoff")
    it = db.get(Item, item)
    it.status = "done"
    it.github_url = "https://github.com/o/r/pull/78"
    db.commit()
    started = _aware(_rows(db, item)[-1].started_at)
    it = db.get(Item, item)
    it.evidence = items_svc.append_evidence(it.evidence, [{
        "kind": "note",
        "detail": fs.forge_note("78", fs.FORGE_MERGED, started - timedelta(days=3))}])
    db.commit()
    assert _aware(_rows(db, item)[-1].ended_at) == started


def test_backfill_ends_an_old_merge_wait_at_the_forge_time(client, key, db):
    old = _item(client, key, "old merged by a person")
    it = db.get(Item, old)
    it.status = "done"
    it.github_url = "https://github.com/o/r/pull/79"
    t0 = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    merged = t0 + timedelta(hours=9)
    it.evidence = items_svc.append_evidence(it.evidence, [{
        "kind": "note", "detail": fs.forge_note("79", fs.FORGE_MERGED, merged)}])
    db.commit()
    db.query(FlowStage).filter(FlowStage.item_id == old).delete()
    db.commit()
    _event(db, it, "claim_next", t0)
    _event(db, it, "update_item", t0 + timedelta(hours=1), status="review")
    _event(db, it, "sign_off", t0 + timedelta(hours=2))
    db.commit()
    fs.backfill(db, project_id=it.project_id)
    rows = _rows(db, old)
    assert [r.stage for r in rows] == [fs.BUILDING, fs.WAITING_FOR_REVIEW, fs.WAITING_TO_MERGE]
    assert _aware(rows[-1].ended_at) == merged


def test_an_old_merged_note_does_not_end_the_wait_of_a_second_pull_request(client, key, db):
    """Evidence only grows: a reopened item still carries what GitHub said of its first PR."""
    item = _item(client, key, "delivered twice")
    it = db.get(Item, item)
    it.status = "done"
    it.github_url = "https://github.com/o/r/pull/80"
    it.evidence = items_svc.append_evidence(it.evidence, [{
        "kind": "note", "url": "https://github.com/o/r/pull/80",
        "detail": fs.forge_note("80", fs.FORGE_MERGED,
                                datetime(2026, 12, 21, 9, tzinfo=timezone.utc))}])
    db.commit()
    assert fs.stage_for(db, db.get(Item, item)) is None
    it = db.get(Item, item)
    it.status = "next"
    db.commit()
    it = db.get(Item, item)
    it.status = "done"
    it.github_url = "https://github.com/o/r/pull/81"
    db.commit()
    it = db.get(Item, item)
    assert fs.forge_outcome(it) is None
    assert fs.stage_for(db, it) == fs.WAITING_TO_MERGE
    assert _stages(db, item)[-1] == fs.WAITING_TO_MERGE
    assert _rows(db, item)[-1].ended_at is None


def test_a_forge_note_counts_only_for_the_pull_request_on_the_record():
    from types import SimpleNamespace

    when = datetime(2026, 12, 21, 9, tzinfo=timezone.utc)

    def note(number, url=None, state=fs.FORGE_MERGED):
        row = {"kind": "note", "detail": fs.forge_note(number, state, when)}
        return row if url is None else dict(row, url=url)

    def item(github_url="", evidence=()):
        return SimpleNamespace(github_url=github_url, pr=None, evidence=list(evidence))

    def opened(url):
        return {"kind": "url", "detail": "draft PR opened by gbfleet for b", "url": url}

    seven = "https://github.com/o/r/pull/7"
    # The same PR, however its url is written; a note without a url goes by its number.
    assert fs.forge_outcome(item(seven, [note("7", seven)])) == (fs.FORGE_MERGED, when)
    assert fs.forge_outcome(item(seven + "/files", [note("7", "https://GitHub.com/O/R/pull/7")]))
    assert fs.forge_outcome(item(seven, [note("7")])) == (fs.FORGE_MERGED, when)
    # Another number, or the same number in another repository, is another pull request.
    assert fs.forge_outcome(item(seven, [note("6", "https://github.com/o/r/pull/6")])) is None
    assert fs.forge_outcome(item(seven, [note("7", "https://github.com/o/other/pull/7")])) is None
    # The newest note about the current PR wins; a newer one about another PR does not.
    assert fs.forge_outcome(item(seven, [
        note("7", seven, fs.FORGE_CLOSED), note("7", seven),
        note("6", "https://github.com/o/r/pull/6", fs.FORGE_CLOSED)])) == (fs.FORGE_MERGED, when)
    # Evidence only: the newest recorded PR is current, and a note never records one — a note
    # about the old PR written after the new PR was opened leaves the new one current.
    six = "https://github.com/o/r/pull/6"
    late = item("", [opened(six), opened(seven), note("6", six, fs.FORGE_CLOSED)])
    assert fs.waited_pr_url(late) == seven
    assert fs.forge_outcome(late) is None
    assert fs.forge_outcome(item("", [opened(six), note("6", six)])) == (fs.FORGE_MERGED, when)
    # No other pull request on the record: the note stands.
    assert fs.forge_outcome(item("", [note("6", six)])) == (fs.FORGE_MERGED, when)
    assert fs.waited_pr_url(item()) == ""
