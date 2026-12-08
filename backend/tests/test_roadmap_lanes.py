"""The roadmap builds itself from PRD state (GRPH-P119, GRPH-2345).

`GET /roadmap?view=lanes` places every PRD of the project in exactly one of Now, Next, Later,
Shipped, with the rule that placed it, evaluated on read. One test per lane rule.

Sabotage: drop the `close_record` check in `roadmap._place` and the Shipped test fails;
count only `in_progress`/`review` as started and the all-done card leaves Now; drop the
`scope_kind == "prd"` filter in `list_lanes` and the line-drain test fails; drop the
settle checks in `_drain_live` and the settled-run tests fail; drop the Next sort and the
decomposed-first test fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, Enrolment, Item, Prd, Run, utcnow

PROJ = "core"  # seeded and opted into public sharing (token below)
TOKEN = "demo-core-roadmap"
OLD = timedelta(days=2)


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


_n = [9000]
_agent_n = [9000]  # agents number apart: two seats in one test must not share (project, number)


def _prd(db, *, status="draft", closed=False, items=(), project=PROJ) -> str:
    _n[0] += 1
    pid = f"CORE-P{_n[0]}"
    db.add(Prd(id=pid, project_id=project, number=_n[0], title=f"PRD {_n[0]}", status=status,
               close_record={"closed_at": "2026-12-01"} if closed else None))
    for k, st in enumerate(items):
        num = _n[0] * 10 + k
        db.add(Item(id=f"CORE-{num}", project_id=project, number=num, title=f"t{k}",
                    status=st, prd_id=pid))
    db.commit()
    return pid


def _run(db, *, scope_kind="prd", scope_id=None, closed_outcome=None, seat=None,
         project=PROJ) -> str:
    """A run. `seat`: None (no seat — open, nothing to settle it by), "present" (a seat agent
    inside presence), "gone" (every seat agent offline), "idle" (a seat, no agent, old)."""
    rid = f"run_{_n[0]}_{scope_kind}_{seat}_{closed_outcome}"
    started = utcnow() - (OLD if seat in ("gone", "idle") else timedelta(0))
    run = Run(id=rid, project_id=project, name="wave", scope_kind=scope_kind,
              scope_id=scope_id, started_at=started)
    if closed_outcome:
        run.closed_at, run.outcome = utcnow(), closed_outcome
    db.add(run)
    db.flush()
    if seat:
        eid = f"enr_{rid}"
        db.add(Enrolment(id=eid, project_id=project, code_hash=eid, role="worker",
                         run_id=rid, created_at=started,
                         expires_at=utcnow() + timedelta(days=1)))
        db.flush()
        if seat in ("present", "gone"):
            _agent_n[0] += 1
            db.add(Agent(id=f"ag_{rid}", project_id=project, number=_agent_n[0], enrolment_id=eid,
                         state="working",
                         last_seen_at=utcnow() - (OLD if seat == "gone" else timedelta(0))))
    db.commit()
    return rid


def _lanes(client, auth, route="project"):
    if route == "project":
        r = client.get(f"/api/roadmap?project_id={PROJ}&view=lanes", headers=auth)
    elif route == "public":
        r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert r.status_code == 200, r.text
    return r.json()


def _card(body, pid) -> dict:
    hits = [c for lane in body["lanes"] for c in lane["prds"] if c["id"] == pid]
    assert len(hits) == 1, f"{pid} is in {len(hits)} lanes, not exactly one"
    return hits[0]


def test_every_prd_is_in_exactly_one_lane_in_lane_order(client, auth, db):
    ids = [_prd(db), _prd(db, status="approved"), _prd(db, items=["in_progress"]),
           _prd(db, closed=True)]
    body = _lanes(client, auth)
    assert [lane["key"] for lane in body["lanes"]] == ["now", "next", "later", "shipped"]
    assert [lane["name"] for lane in body["lanes"]] == ["Now", "Next", "Later", "Shipped"]
    every = [c["id"] for lane in body["lanes"] for c in lane["prds"]]
    assert len(every) == len(set(every))
    project_prds = set(db.scalars(Prd.__table__.select().with_only_columns(Prd.id)
                                  .where(Prd.project_id == PROJ)))
    assert set(every) == project_prds
    for pid in ids:
        assert _card(body, pid)["rule"]


def test_closed_is_shipped(client, auth, db):
    pid = _prd(db, status="approved", closed=True, items=["done", "in_progress"])
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"]) == ("shipped", "closed")
    assert card["note"] is None


@pytest.mark.parametrize("status", ["in_progress", "review", "done"])
def test_a_started_item_puts_an_unclosed_prd_in_now(client, auth, db, status):
    pid = _prd(db, status="draft", items=["backlog", status])
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"]) == ("now", "item started")
    assert card["note"] is None  # not every item is done


def test_every_item_done_reads_ready_to_close_in_now(client, auth, db):
    pid = _prd(db, status="approved", items=["done", "done"])
    card = _card(_lanes(client, auth), pid)
    assert card["lane"] == "now"
    assert card["note"] == "all tasks done, ready to close"
    assert (card["done"], card["total"]) == (2, 2)


@pytest.mark.parametrize("seat", [None, "present"])
def test_an_open_run_scoped_to_the_prd_puts_it_in_now(client, auth, db, seat):
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_id=pid, seat=seat)
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"], card["drain_live"]) == ("now", "drain live", True)


@pytest.mark.parametrize("outcome", ["drained", "stalled", "idle", "exited"])
def test_a_settled_run_does_not_hold_now(client, auth, db, outcome):
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_id=pid, closed_outcome=outcome, seat="present")
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["drain_live"]) == ("next", False)


@pytest.mark.parametrize("seat", ["gone", "idle"])
def test_an_open_run_that_has_settled_on_read_does_not_hold_now(client, auth, db, seat):
    """Every seat agent out of presence, or past the idle window: what the Runs report
    reads as over. The PRD falls back to its items with no manual step."""
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_id=pid, seat=seat)
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["drain_live"]) == ("next", False)
    assert db.get(Run, f"run_{_n[0]}_prd_{seat}_None").closed_at is None, \
        "a read must not write — the public route is a GET"


def test_a_line_drain_alone_does_not_put_a_prd_in_now(client, auth, db):
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_kind="line", scope_id=pid, seat="present")  # even naming the same id
    _run(db, scope_kind=None, scope_id=None, seat="present")  # unscoped project drain
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["drain_live"]) == ("next", False)


def test_approved_nothing_started_is_next_decomposed_first(client, auth, db):
    bare = _prd(db, status="approved")
    decomposed = _prd(db, status="approved", items=["backlog", "next", "blocked"])
    body = _lanes(client, auth)
    assert (_card(body, bare)["lane"], _card(body, bare)["rule"]) == \
        ("next", "approved, not decomposed")
    assert (_card(body, decomposed)["lane"], _card(body, decomposed)["rule"]) == \
        ("next", "approved, decomposed, nothing started")
    order = [c["id"] for c in body["lanes"][1]["prds"]]
    assert order.index(decomposed) < order.index(bare)
    rules = [c["rule"] for c in body["lanes"][1]["prds"]]
    assert rules == sorted(rules, key=lambda r: r != "approved, decomposed, nothing started")


@pytest.mark.parametrize("status", ["draft", "review"])
def test_draft_or_under_grill_is_later(client, auth, db, status):
    pid = _prd(db, status=status, items=["backlog"])
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"]) == ("later", "draft or under grill")


def test_the_public_and_embed_route_reads_the_same_lanes(client, auth, db):
    _prd(db, status="approved", items=["review"])
    _prd(db, closed=True)
    assert _lanes(client, auth, "public") == _lanes(client, auth, "project")


def test_the_hosted_route_reads_the_same_lanes(client, auth, db, monkeypatch):
    from tests.test_prd43 import _setup_host_routing

    monkeypatch.setattr("app.config.settings.hosted_mode", True)
    _setup_host_routing(client, auth)
    pid = _prd(db, status="approved", items=["in_progress"], project="proj_host_test")
    r = client.get("/mobile/roadmap?view=lanes", headers={"host": "acme.graphban.dev"})
    assert r.status_code == 200, r.text
    assert _card(r.json(), pid)["lane"] == "now"


def test_an_unknown_view_is_refused_and_the_default_is_unchanged(client, auth):
    assert client.get(f"/api/roadmap?project_id={PROJ}&view=gantt",
                      headers=auth).status_code == 422
    assert isinstance(client.get(f"/api/roadmap?project_id={PROJ}", headers=auth).json(), list)
