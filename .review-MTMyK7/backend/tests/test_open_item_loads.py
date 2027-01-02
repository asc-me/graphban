"""GRPH-2970: the collision partition and `fleet_status` do not load finished items' bodies.

`collision_clusters` read every item of the project with its evidence, then dropped the done
ones in Python. On a project of about 3,000 items that was over a third of the server's CPU.
"""
from datetime import timedelta

import pytest
from sqlalchemy import event, inspect

from app.db import SessionLocal
from app.models import Item, Link, utcnow
from app.services import collision, fleet
from app.services import items as items_svc
from app.services import prioritization as prio

_BODIES = {"evidence", "description", "bounce_reason"}


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _project(db, done: int = 0) -> None:
    """claimable, abandoned, held, review, blocked and done items, one waiting on a done one."""
    old = utcnow() - timedelta(days=3)
    rows = [
        dict(id="o-next", status="next", touchpoints=["a.py"]),
        dict(id="o-same", status="backlog", touchpoints=["a.py"]),
        dict(id="o-stale", status="in_progress", touchpoints=["b.py"],
             claimed_by="gone", claimed_at=old),
        dict(id="o-live", status="in_progress", touchpoints=["c.py"],
             claimed_by="here", claimed_at=utcnow()),
        dict(id="o-review", status="review", touchpoints=["d.py"]),
        dict(id="o-blocked", status="blocked", touchpoints=["e.py"]),
        dict(id="o-held", status="next", touchpoints=["f.py"], blocker="waiting on a person"),
        dict(id="o-after-done", status="next", touchpoints=["g.py"]),
        dict(id="o-after-open", status="next", touchpoints=["h.py"]),
        dict(id="d-dep", status="done", touchpoints=["a.py"]),
    ] + [dict(id=f"d-{i}", status="done", touchpoints=["a.py"]) for i in range(done)]
    blob = [{"kind": "note", "detail": "x" * 20_000, "url": ""}]
    for n, r in enumerate(rows):
        db.add(Item(project_id="core", number=9000 + n, title=r["id"], description="body",
                    sort_order=n, evidence=blob if r["status"] == "done" else [], **r))
    db.add(Link(project_id="core", a="o-after-done", b="d-dep", type="dependency"))
    db.add(Link(project_id="core", a="o-after-open", b="o-next", type="dependency"))
    db.commit()
    db.expunge_all()


class _Loads:
    """Finished items built from a row, and which of them came with their evidence."""

    def __enter__(self):
        self.done, self.with_evidence = [], []
        event.listen(Item, "load", self._seen)
        return self

    def _seen(self, target, _context):
        if target.__dict__.get("status") == "done":
            self.done.append(target.id)
            if "evidence" in target.__dict__:
                self.with_evidence.append(target.id)

    def __exit__(self, *exc):
        event.remove(Item, "load", self._seen)


def _ids(clusters):
    return {i for c in clusters for i in c["items"]}


@pytest.mark.parametrize("read", [collision.clusters_for_project, collision.open_clusters])
@pytest.mark.parametrize("predict", [False, True], ids=["declared", "predicted"])
def test_the_partition_loads_no_finished_items_evidence(db, read, predict):
    """`predict`: an open item with no touchpoints makes the partition read the whole project."""
    _project(db, done=500)
    if predict:
        db.add(Item(id="o-bare", project_id="core", number=9900, title="bare", status="next"))
        db.commit()
        db.expunge_all()
    with _Loads() as loads:
        read(db, "core")
    assert loads.with_evidence == []


def test_the_partition_builds_no_finished_item(db):
    """Acceptance 1: 5 open items, 500 done ones with 20 KB of evidence each."""
    blob = [{"kind": "note", "detail": "x" * 20_000, "url": ""}]
    db.add_all([Item(id=f"n-{i}", project_id="core", number=9000 + i, title=f"n{i}", sort_order=i,
                     status="next" if i < 5 else "done", touchpoints=["a.py"], evidence=blob)
                for i in range(505)])
    # One open item waits on a finished one: its blocker is not built either.
    db.add(Link(project_id="core", a="n-0", b="n-10", type="dependency"))
    db.commit()
    db.expunge_all()
    with _Loads() as loads:
        clusters = collision.clusters_for_project(db, "core")
    assert loads.done == []
    assert {"n-0", "n-1", "n-2", "n-3", "n-4"} <= _ids(clusters)


@pytest.mark.parametrize("open_only", [False, True])
def test_a_finished_far_blocker_that_has_not_landed_still_blocks(db, monkeypatch, open_only):
    """GRPH-2579 holds in the open-only context: done in a linked project is not landed."""
    from app.models import Project
    from app.services import project_links

    db.add(Project(id="far2970", name="Far", tag="FARX"))
    db.flush()
    db.add(Item(id="far-dep", project_id="far2970", number=1, title="far", status="done",
                evidence=[{"kind": "url", "url": "https://github.com/a/b/pull/1"}]))
    db.add(Item(id="near", project_id="core", number=9950, title="near", status="next"))
    db.add(Link(project_id="core", a="near", b="far-dep", type="dependency"))
    db.commit()
    monkeypatch.setattr(project_links, "reaches", lambda db, pid: ["far2970"])
    ctx = prio.context(db, "core", open_only=open_only)
    assert prio.blocked_by(ctx, ctx.by_id["near"]) == ["far-dep"]


@pytest.mark.parametrize("read", [
    lambda db: collision.serialisation_preview(db, "core", ["a.py"]),
    lambda db: fleet.held_items(db, "core"),
], ids=["serialisation_preview", "held_items"])
def test_an_open_only_read_builds_no_finished_item(db, read):
    _project(db, done=20)
    with _Loads() as loads:
        read(db)
    assert loads.done == []


def test_a_prediction_still_learns_from_a_finished_linked_item(db, monkeypatch):
    from app.services import code_graph

    monkeypatch.setattr(code_graph, "search_code", lambda *a, **k: [])
    _project(db, done=5)
    db.add(Item(id="o-bare", project_id="core", number=9900, title="bare", status="next"))
    db.add(Link(project_id="core", a="d-3", b="o-bare", type="semantic"))
    db.commit()
    db.expunge_all()
    with _Loads() as loads:
        clusters = collision.clusters_for_project(db, "core")
    assert set(loads.done) == {"d-3"} and loads.with_evidence == []
    mine = next(c for c in clusters if "o-bare" in c["items"])
    assert "a.py" in mine["areas"]


def test_a_reservation_is_scoped_to_its_project_without_building_items(db):
    from app.models import Agent, AreaReservation, Project

    _project(db, done=20)
    db.add_all([Project(id="far2970", name="Far", tag="FARX"),
                Agent(id="AG-2970", project_id="core", number=991, last_seen_at=utcnow())])
    db.flush()
    db.add(Item(id="elsewhere", project_id="far2970", number=1, title="far", status="next"))
    db.flush()
    later = utcnow() + timedelta(hours=1)
    db.add_all([AreaReservation(item_id=i, agent_id="AG-2970", area="a.py", expires_at=later)
                for i in ("o-next", "elsewhere")])
    db.commit()
    db.expunge_all()
    with _Loads() as loads:
        held = fleet.active_reservations(db, "core")
    assert [r.item_id for r in held] == ["o-next"] and loads.done == []


def test_the_answers_match_a_partition_over_every_item(db, monkeypatch):
    """The query may drop only what Python used to drop after loading everything."""
    _project(db, done=5)

    def answers():
        db.expunge_all()
        return (collision.clusters_for_project(db, "core"),
                collision.clusters_for_project(db, "core", status="done"),
                collision.open_clusters(db, "core"),
                collision.serialisation_preview(db, "core", ["a.py"]),
                fleet.held_items(db, "core"))

    new = answers()
    real = items_svc.list_items

    def full_then_filter(db, project_id=None, status=None, *, open_only=False, light=False):
        return [i for i in real(db, project_id, status) if not (open_only and i.status == "done")]

    monkeypatch.setattr(items_svc, "list_items", full_then_filter)
    whole = prio.context
    monkeypatch.setattr(prio, "context", lambda db, pid, **_: whole(db, pid))
    monkeypatch.setattr(items_svc, "list_items_done_light", lambda db, pid=None: real(db, pid))
    old = answers()
    assert new == old
    assert new[0] and new[1] and new[2] and new[4]


def test_an_abandoned_item_and_one_after_a_done_item_are_offered(db):
    _project(db)
    offered = _ids(collision.clusters_for_project(db, "core"))
    keys = {i: db.get(Item, i).key for i in
            ("o-stale", "o-after-done", "o-after-open", "o-blocked", "d-dep")}
    has = {i for i, k in keys.items() if k in offered or i in offered}
    assert has == {"o-stale", "o-after-done"}


def test_the_context_keeps_every_item_in_order_with_open_ones_whole(db):
    _project(db, done=5)
    full = [i.id for i in items_svc.list_items(db, project_id="core")]
    db.expunge_all()
    ctx = prio.context(db, "core")
    assert [i.id for i in ctx.items] == full
    for it in ctx.items:
        missing = _BODIES & inspect(it).unloaded
        assert missing == (_BODIES if it.status == "done" else set()), it.id
    assert ctx.by_id["d-dep"].evidence[0]["detail"].startswith("xxx")
