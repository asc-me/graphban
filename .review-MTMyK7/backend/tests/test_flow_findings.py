"""Findings (GRPH-2982, P146 "Findings" part 1).

The server turns the timings into a short ranked list from fixed rules. Acceptance:

- for each rule, a fixture that meets it yields the finding with the right hours and items,
  and a fixture just under it does not;
- the same data gives the same findings in the same order.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.models import Delegation, FlowCiJob, FlowStage
from app.services import flow_findings as ff
from app.services import flow_stages as fs
from app.services import items as items_svc
from app.services.flow_findings import CiJobFacts, CiRunFacts, FlowFacts, ItemFacts


def _it(key, reasons=(), recorded=False, setup=None, **hours):
    return ItemFacts(key=key, stage_hours=hours, bounce_reasons=tuple(reasons),
                     blocked_reason_recorded=recorded, setup_hours=setup)


def _rules(facts):
    return {f["rule"]: f for f in ff.findings(facts)}


# Every stage fixture: 100 hours from handout on, of which `x` are in the stage under test.
# Building fills the rest, split over two items; ready never counts toward the share.

def _stage_facts(stage, x, *, recorded=False, reasons=()):
    return FlowFacts(items=(
        _it("A-1", reasons=reasons, recorded=recorded, building=50 - x, ready=500,
            **{stage: x * 0.75}),
        _it("A-2", recorded=recorded, building=50, **{stage: x * 0.25}),
    ))


@pytest.mark.parametrize("rule, stage, threshold", [
    (ff.REWORK, fs.WAITING_FOR_REWORK, ff.REWORK_SHARE),
    (ff.REVIEW_WAIT, fs.WAITING_FOR_REVIEW, ff.REVIEW_WAIT_SHARE),
    (ff.UNEXPLAINED_BLOCKED, fs.BLOCKED, ff.UNEXPLAINED_BLOCKED_SHARE),
    (ff.MERGE_WAIT, fs.WAITING_TO_MERGE, ff.MERGE_WAIT_SHARE),
])
def test_stage_rule_at_threshold_finds_and_just_under_does_not(rule, stage, threshold):
    at = _rules(_stage_facts(stage, threshold * 100))
    assert rule in at
    f = at[rule]
    assert f["stage"] == stage
    assert f["hours"] == pytest.approx(threshold * 100, abs=0.01)
    assert f["share"] == pytest.approx(threshold, abs=0.001)
    assert f["items"] == ["A-1", "A-2"]          # largest contribution first
    assert f["try"] and f["title"]
    assert f["skill"] == ff.SKILLS[rule]
    assert rule not in _rules(_stage_facts(stage, threshold * 100 - 0.5))


def test_rework_names_the_most_common_bounce_reasons():
    reasons = ["tests missing\nmore detail", "tests missing", "  wrong   file ", "typo", "wrong file"]
    f = _rules(_stage_facts(fs.WAITING_FOR_REWORK, 30, reasons=reasons))[ff.REWORK]
    assert f["reasons"] == [{"reason": "tests missing", "count": 2},
                            {"reason": "wrong file", "count": 2},
                            {"reason": "typo", "count": 1}]
    assert '"tests missing" (2)' in f["try"]


def test_review_wait_compares_with_the_reviewers_that_were_live():
    facts = _stage_facts(fs.WAITING_FOR_REVIEW, 40)
    f = _rules(FlowFacts(items=facts.items, reviewers_live=1))[ff.REVIEW_WAIT]
    assert f["reviewers_live"] == 1
    assert "2 items waited for a reviewer while 1 reviewer reviewed" in f["try"]
    none = _rules(facts)[ff.REVIEW_WAIT]
    assert none["reviewers_live"] is None and "no reviewer activity" in none["try"]


def test_a_block_with_a_recorded_reason_is_not_a_finding():
    assert ff.UNEXPLAINED_BLOCKED not in _rules(_stage_facts(fs.BLOCKED, 40, recorded=True))
    mixed = FlowFacts(items=(_it("A-1", building=50, blocked=10),
                             _it("A-2", recorded=True, building=30, blocked=10)))
    f = _rules(mixed)[ff.UNEXPLAINED_BLOCKED]
    assert f["hours"] == 10 and f["items"] == ["A-1"]


def test_setup_rule_reads_only_items_with_the_split():
    def facts(setup):
        return FlowFacts(items=(_it("A-1", setup=setup, building=10),
                                _it("A-2", setup=setup, building=10),
                                _it("A-3", building=100)))     # no split: not in the share
    f = _rules(facts(2.5))[ff.SETUP]
    assert f["stage"] == fs.BUILDING
    assert f["hours"] == 5.0 and f["share"] == 0.25
    assert f["items"] == ["A-1", "A-2"]
    assert ff.SETUP not in _rules(facts(2.49))
    # No item reported the split: not measured, never a zero-hour finding.
    assert ff.SETUP not in _rules(FlowFacts(items=(_it("A-1", building=10),)))


def _job(name, running, wait=None):
    return CiJobFacts(name=name, running_hours=running, runner_wait_hours=wait)


def test_runner_wait_longer_than_running_finds_and_equal_does_not():
    def facts(wait):
        return FlowFacts(ci_runs=(
            CiRunFacts(item="A-1", jobs=(_job("backend", 1.0, wait), _job("web", 1.0, wait))),
            CiRunFacts(item="A-2", jobs=(_job("backend", 1.0, None),)),   # wait not measured
        ))
    f = _rules(facts(1.6))[ff.RUNNER_WAIT]
    assert f["stage"] == ff.CI_STAGE
    assert f["hours"] == 3.2 and f["running_hours"] == 3.0
    assert f["share"] == round(3.2 / 6.2, 3)
    assert f["items"] == ["A-1"]
    assert ff.RUNNER_WAIT not in _rules(facts(1.5))      # 3.0 wait, 3.0 running: not longer


def test_one_job_deciding_most_runs_finds_and_half_does_not():
    def run(item, slow):
        return CiRunFacts(item=item, jobs=(_job("lint", 0.1),
                                           _job("backend", 1.0 if slow == "backend" else 0.5),
                                           _job("web", 1.0 if slow == "web" else 0.5)))
    single = CiRunFacts(item="A-9", jobs=(_job("web", 9.0),))   # one job decides nothing
    f = _rules(FlowFacts(ci_runs=(run("A-1", "backend"), run("A-2", "backend"),
                                  run("A-3", "web"), single)))[ff.DECIDING_JOB]
    assert f["job"] == "backend" and f["runs_decided"] == 2 and f["runs"] == 3
    assert f["hours"] == 2.0 and f["share"] == round(2 / 3, 3)
    assert f["items"] == ["A-1", "A-2"]
    half = FlowFacts(ci_runs=(run("A-1", "backend"), run("A-2", "web")))
    assert ff.DECIDING_JOB not in _rules(half)


def test_no_data_yields_no_findings():
    assert ff.findings(FlowFacts()) == []
    assert ff.findings(FlowFacts(items=(_it("A-1", ready=40),))) == []


def _busy():
    items = [_it(f"A-{i}", reasons=[f"reason {i % 3}"], building=5, waiting_for_rework=4,
                 waiting_for_review=3, blocked=1, waiting_to_merge=2, setup=2)
             for i in range(12)]
    runs = [CiRunFacts(item=f"A-{i}", jobs=(_job("backend", 1.0, 2.0), _job("web", 0.5, 2.0)))
            for i in range(12)]
    return items, runs


def test_same_data_gives_the_same_findings_in_the_same_order():
    items, runs = _busy()
    first = ff.findings(FlowFacts(items=tuple(items), ci_runs=tuple(runs), reviewers_live=2))
    assert [f["rule"] for f in first] == [ff.REWORK, ff.RUNNER_WAIT, ff.REVIEW_WAIT,
                                          ff.SETUP, ff.MERGE_WAIT, ff.DECIDING_JOB,
                                          ff.UNEXPLAINED_BLOCKED]
    hours = [f["hours"] for f in first]
    assert hours == sorted(hours, reverse=True)
    rng = random.Random(2982)
    for _ in range(5):
        rng.shuffle(items)
        rng.shuffle(runs)
        again = ff.findings(FlowFacts(items=tuple(items), ci_runs=tuple(runs), reviewers_live=2))
        assert again == first


def test_equal_hours_keep_the_order_of_the_rules():
    facts = FlowFacts(items=(_it("A-1", building=50, waiting_for_rework=25,
                                 waiting_for_review=25),))
    assert [f["rule"] for f in ff.findings(facts)] == [ff.REWORK, ff.REVIEW_WAIT]


# ---- the loader -------------------------------------------------------------------------

@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


START = datetime(2026, 12, 1, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def _h(hours):
    return START + timedelta(hours=hours)


def _rows(db, item, *spans):
    db.execute(delete(FlowStage).where(FlowStage.item_id == item.id))
    for stage, a, b in spans:
        db.add(FlowStage(project_id=item.project_id, item_id=item.id, stage=stage,
                         started_at=a, ended_at=b))


def test_facts_for_clips_rows_to_the_period_and_reads_reasons_blocks_and_ci(db):
    one = items_svc.create_item(db, project_id="core", title="flow findings one")
    two = items_svc.create_item(db, project_id="core", title="flow findings two")
    _rows(db, one,
          (fs.READY, _h(-10), _h(-2)),
          (fs.BUILDING, _h(-2), _h(2)),                 # 2 h inside the period
          (fs.WAITING_FOR_REWORK, _h(2), _h(10)),
          (fs.BLOCKED, _h(10), _h(13)),
          (fs.WAITING_TO_MERGE, _h(13), _h(30)))         # 11 h inside
    _rows(db, two, (fs.WAITING_FOR_REVIEW, _h(1), _h(4)), (fs.BLOCKED, _h(21), None))  # open
    two.evidence = [{"kind": "note", "detail": "blocker cleared on leaving blocked: waits on X"}]
    db.add(Delegation(id="FF-D1", project_id="core", item_id=one.id, delegated_by=_agent(db),
                      lane="backend", requested_tier="cheap",
                      outcome="bounced", bounce_reason="tests missing", finished_at=_h(5)))
    db.add(Delegation(id="FF-D2", project_id="core", item_id=one.id, delegated_by=_agent(db),
                      lane="backend", requested_tier="cheap", outcome="bounced",
                      bounce_reason="before the period", finished_at=_h(-5)))
    for key, name, q, s, c in (("1", "backend", 3, 4, 6), ("2", "web", 3, 3.5, 4),
                               ("3", "old", -9, -8, -7)):
        db.add(FlowCiJob(project_id="core", item_id=one.id, head_commit="abc",
                         run_key="r1" if key != "3" else "r0", job_key=key, name=name,
                         queued_at=_h(q), started_at=_h(s), completed_at=_h(c)))
    db.commit()

    facts = ff.facts_for(db, "core", START, END, now=_h(48))
    by = {it.key: it for it in facts.items}
    a = by[one.key]
    assert a.stage_hours == {fs.BUILDING: 2.0, fs.WAITING_FOR_REWORK: 8.0, fs.BLOCKED: 3.0,
                             fs.WAITING_TO_MERGE: 11.0}
    assert a.bounce_reasons == ("tests missing",)
    assert a.blocked_reason_recorded is False and a.setup_hours is None
    b = by[two.key]
    assert b.stage_hours == {fs.WAITING_FOR_REVIEW: 3.0, fs.BLOCKED: 3.0}  # clipped at the end
    assert b.blocked_reason_recorded is True
    assert len(facts.ci_runs) == 1
    run = facts.ci_runs[0]
    assert run.item == one.key
    assert {j.name: (j.runner_wait_hours, j.running_hours) for j in run.jobs} == {
        "backend": (1.0, 2.0), "web": (0.5, 0.5)}

    found = {f["rule"]: f for f in ff.for_period(db, "core", START, END, now=_h(48))}
    assert found[ff.UNEXPLAINED_BLOCKED]["hours"] == 3.0
    assert found[ff.UNEXPLAINED_BLOCKED]["items"] == [one.key]
    assert found[ff.REWORK]["reasons"] == [{"reason": "tests missing", "count": 1}]
    assert found[ff.DECIDING_JOB]["job"] == "backend"


def _agent(db):
    from app.models import Agent
    agent = db.get(Agent, "FLOW-FINDINGS-A1")
    if agent is None:
        agent = Agent(id="FLOW-FINDINGS-A1", project_id="core", number=982001)
        db.add(agent)
        db.flush()
    return agent.id


# ---- fewer than 10 measured items (GRPH-2983) ---------------------------------------------

def _many(n):
    items, runs = _busy()
    while len(items) < n:
        items += items
    items = [ItemFacts(key=f"A-{i:02}", stage_hours=it.stage_hours,
                       bounce_reasons=it.bounce_reasons, setup_hours=it.setup_hours)
             for i, it in enumerate(items[:n])]
    # An item only in the backlog is not a measured item, and does not lift the count.
    items.append(_it("B-1", ready=100))
    return FlowFacts(items=tuple(items), ci_runs=tuple(runs), reviewers_live=2)


def test_nine_items_hold_the_findings_back_and_keep_total_bar_and_table():
    view = ff.summary(_many(9))
    assert view["item_count"] == 9
    assert view["findings"] is None
    held = view["findings_held"]
    assert held["min_items"] == 10 and held["item_count"] == 9
    assert "9 items" in held["reason"] and "not a statistical test" in held["reason"]
    # 9 items x 15 hours from handout on; ready (and B-1) never enter the total.
    assert view["total"]["hours"] == 135.0
    bar = {s["stage"]: s["hours"] for s in view["stage_bar"]["stages"]}
    assert fs.READY not in bar
    assert sum(bar.values()) == view["stage_bar"]["total_hours"] == 135.0
    assert bar[fs.BUILDING] == 45.0 and bar[fs.WAITING_FOR_REWORK] == 36.0
    assert [row["item"] for row in view["items"]] == [f"A-{i:02}" for i in range(9)]
    assert view["items"][0]["hours"] == 15.0


def test_ten_items_show_the_findings():
    view = ff.summary(_many(10))
    assert view["item_count"] == 10
    assert view["findings_held"] is None
    assert view["findings"] == ff.findings(_many(10))
    assert ff.REWORK in {f["rule"] for f in view["findings"]}
    assert len(view["items"]) == 10


def test_no_items_hold_the_findings_back_and_shares_are_not_zero():
    view = ff.summary(FlowFacts())
    assert view["item_count"] == 0 and view["findings"] is None
    assert "only 0 items were" in view["findings_held"]["reason"]
    assert all(s["share"] is None for s in view["stage_bar"]["stages"])
    assert ff.summary(_many(1))["findings_held"]["reason"].startswith(
        "Findings are held back: only 1 item was measured")


def test_summary_for_period_counts_items_from_the_ledger(db):
    made = [items_svc.create_item(db, project_id="core", title=f"flow few {i}")
            for i in range(10)]
    for it in made:
        _rows(db, it, (fs.BUILDING, _h(1), _h(3)), (fs.WAITING_FOR_REWORK, _h(3), _h(4)))
    db.commit()
    keys = {it.key for it in made}

    def view():
        v = ff.summary_for_period(db, "core", START, END, now=_h(48))
        mine = [row for row in v["items"] if row["item"] in keys]
        return v, mine

    v, mine = view()
    assert len(mine) == 10 and all(row["hours"] == 3.0 for row in mine)
    assert v["item_count"] >= 10 and v["findings"] is not None and v["findings_held"] is None

    db.execute(delete(FlowStage).where(FlowStage.project_id == "core"))
    for it in made[:9]:
        _rows(db, it, (fs.BUILDING, _h(1), _h(3)), (fs.WAITING_FOR_REWORK, _h(3), _h(4)))
    db.commit()
    v, mine = view()
    assert v["item_count"] == 9 and len(mine) == 9
    assert v["total"]["hours"] == 27.0
    assert v["findings"] is None and "9 items" in v["findings_held"]["reason"]


def _ten(missing):
    """Ten items, the first `missing` of them without the setup split."""
    return FlowFacts(items=tuple(
        _it(f"A-{i}", setup=None if i < missing else 5.0, building=10) for i in range(10)))


def test_over_half_lacking_the_split_holds_the_setup_finding_and_gives_the_count():
    six, five = _ten(6), _ten(5)
    assert ff.SETUP not in _rules(six)
    notice = ff.summary(six)["setup_notice"]
    assert notice["missing"] == 6 and notice["item_count"] == 10
    assert "6 of 10" in notice["reason"]
    # Total building time is reported either way.
    stages = {s["stage"]: s["hours"] for s in ff.summary(six)["stage_bar"]["stages"]}
    assert stages[fs.BUILDING] == 100.0
    assert ff.SETUP in _rules(five)
    assert ff.summary(five)["setup_notice"] is None


# ---- GRPH-3035: merge waits nobody could read --------------------------------------------

def test_the_left_out_merge_waits_are_counted_with_their_reasons():
    facts = FlowFacts(items=(_it("A-1", building=5),), merge_unread=(
        ("A-2", "no token"), ("A-3", "GitHub answered 404"), ("A-4", "GitHub answered 404")))
    left = ff.summary(facts)["merge_wait_left_out"]
    assert left["count"] == 3
    assert left["reasons"] == [{"reason": "GitHub answered 404", "count": 2},
                               {"reason": "no token", "count": 1}]
    assert left["items"] == ["A-2", "A-3", "A-4"]
    assert left["sentence"].startswith("3 items are left out of Waiting to merge")
    assert ff.summary(FlowFacts(items=(_it("A-1", building=5),)))["merge_wait_left_out"] is None


def test_an_unreadable_merge_wait_adds_no_hours_to_the_finding():
    # 30 h of merge wait out of 100 would be a finding; left out, it is not there to be one.
    facts = FlowFacts(items=tuple(_it(f"A-{n}", building=10) for n in range(10)),
                      merge_unread=(("A-99", "no token"),))
    summary = ff.summary(facts)
    assert all(f["rule"] != ff.MERGE_WAIT for f in summary["findings"])
    w2m = next(s for s in summary["stage_bar"]["stages"] if s["stage"] == fs.WAITING_TO_MERGE)
    assert w2m["hours"] == 0
