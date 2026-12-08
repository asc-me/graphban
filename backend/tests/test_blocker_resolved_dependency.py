"""A blocker naming a closed-without-delivering item stays blocked (GRPH-2021).

GRPH-2015 and GRPH-2016 were blocked on GRPH-2014, which was closed `superseded` (its
work re-filed as pieces not yet filed). A closure is stored `done`, so
`_satisfied_blocker_keys` read it as met: both went back to `next` with "blocker
cleared: GRPH-2014 done", and re-blocking them on GRPH-2014 was undone on the same
call. A closure delivered nothing (GRPH-1671, GRPH-2017): it satisfies no blocker.
"""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import items as items_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _closed(db, *, resolution=None):
    other = items_svc.create_item(db, project_id="core", title="replacement")
    dep = items_svc.create_item(db, project_id="core", title="S1 whole")
    row = db.get(Item, dep.id)
    row.status = "done"
    if resolution:
        row.resolution = {"kind": resolution, "of": other.id, "reason": "re-cut"}
    db.commit()
    db.refresh(row)
    return row


def _notes(it):
    return [e.get("detail", "") for e in (it.evidence or []) if e.get("kind") == "note"]


@pytest.mark.parametrize("kind", ["superseded", "duplicate"])
def test_a_blocker_on_a_resolved_item_stays_blocked(db, kind):
    dep = _closed(db, resolution=kind)
    waiting = items_svc.create_item(db, project_id="core", title="S2", status="blocked")
    out = items_svc.update_item(db, waiting.id, blocker=f"needs {dep.key}")
    assert out.status == "blocked" and out.blocker == f"needs {dep.key}"
    assert not any("blocker cleared" in n for n in _notes(out))

    # The drain pass that runs when a dependency lands does not release it either.
    assert items_svc.release_when_named_blockers_done(db, dep) == []
    db.refresh(out)
    assert out.status == "blocked"

    # Re-blocking with the same blocker on the same call is kept, not undone.
    again = items_svc.update_item(db, waiting.id, status="blocked",
                                  blocker=f"waits on {dep.key}")
    assert again.status == "blocked" and again.blocker == f"waits on {dep.key}"
    assert not any("blocker cleared" in n for n in _notes(again))

    # Leaving blocked with the blocker untouched is refused, naming the closure.
    with pytest.raises(items_svc.BlockerDisagrees) as e:
        items_svc.update_item(db, waiting.id, status="next")
    msg = str(e.value)
    assert dep.key in msg and f"closed {kind} without delivering" in msg


def test_a_next_item_given_a_resolved_blocker_becomes_blocked(db):
    dep = _closed(db, resolution="superseded")
    nxt = items_svc.create_item(db, project_id="core", title="S3", status="next")
    out = items_svc.update_item(db, nxt.id, blocker=f"needs {dep.key}")
    assert out.status == "blocked" and out.blocker


def test_a_blocker_written_on_a_delivered_item_is_refused(db):
    # GRPH-2348: it used to be written and released on the same call, answering success.
    dep = _closed(db)
    waiting = items_svc.create_item(db, project_id="core", title="S2", status="blocked")
    with pytest.raises(items_svc.BlockerAlreadySatisfied) as e:
        items_svc.update_item(db, waiting.id, blocker=f"needs {dep.key}")
    assert dep.key in str(e.value)
    db.rollback()
    db.refresh(waiting)
    assert waiting.status == "blocked" and not waiting.blocker
