"""A push shrinks reservations to the diff (GRPH-2611).

Touchpoints stay. The seat stays. A file the diff did not touch stops reserving, so the
next drain cycle can seat something else on it. A file the diff did touch stays, whole,
until the code map can place every changed line inside a symbol that still collides
with that file.
"""
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "fleet" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from gbfleet.scheduler import hold_own_seats  # noqa: E402

from app.models import Agent, AreaReservation, Item  # noqa: E402
from app.services import collision as collision_svc  # noqa: E402
from app.services import fleet as fleet_svc  # noqa: E402
from app.services import items as items_svc  # noqa: E402

HEAD = "aaf6132e1d4c77b2c9a1e5f0b3d8a7c6e5f4d3c2"
MIGRATION = "backend/alembic/versions/0191_shrink.py"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _project(client, auth, name):
    made = client.post("/api/projects", json={"name": name}, headers=auth)
    assert made.status_code in (200, 201), made.text
    proj = made.json()["id"]
    minted = client.post("/api/fleet/keys",
                         json={"project_id": proj, "role": "planner", "wave": "wave-1"},
                         headers=auth)
    assert minted.status_code == 201, minted.text
    return proj, minted.json()["plaintext"]


def _agent(db, proj, n):
    agent = Agent(id=f"SH-A{n}", project_id=proj, number=n, label=f"shrink-{n}",
                  active_role="worker")
    db.add(agent)
    db.commit()
    return agent


def _item(db, proj, title, touchpoints, *, status="next"):
    return items_svc.create_item(db, title=title, project_id=proj,
                                 touchpoints=touchpoints, status=status)


def _hold(db, agent_id, item, areas, *, predicted=False):
    fleet_svc.reserve_areas(
        db, agent_id=agent_id, item_id=item.id, areas=areas,
        expires_at=items_svc.utcnow() + timedelta(seconds=600), predicted=predicted)
    db.commit()


def _areas(db, item_id) -> set[str]:
    db.expire_all()
    return {r.area for r in db.scalars(
        select(AreaReservation).where(AreaReservation.item_id == item_id))}


def _post(client, key, **body):
    return client.post("/api/fleet/observations", json=body, headers={"X-API-Key": key})


def _cluster(db, proj, item_id):
    found = [c for c in collision_svc.clusters_for_project(db, proj)
             if item_id in (c.get("items") or [])]
    assert len(found) == 1, found
    return found[0]


# ---- the decision, with no database -------------------------------------------------------


def test_kept_areas_drops_a_file_the_diff_did_not_touch():
    assert fleet_svc.kept_areas(["pkg/a.py", "pkg/b.py"], ["pkg/a.py"], {}, {}) == ["pkg/a.py"]


def test_kept_areas_narrows_a_glob_to_the_file_the_diff_changed():
    """A predicted `pkg/*` must stop blocking `pkg/b.py` once the push only edited `pkg/a.py`."""
    assert fleet_svc.kept_areas(["pkg/*", "other.py"], ["pkg/a.py"], {}, {}) == ["pkg/a.py"]
    assert fleet_svc.kept_areas(["pkg"], ["pkg/a.py", "pkg/b.py"], {}, {}) == [
        "pkg/a.py", "pkg/b.py"]


def test_a_test_glob_covers_the_test_the_diff_changed_even_though_it_does_not_collide():
    """GRPH-1399: `backend/tests/*` does not collide with one named test. It still covers it.

    The diff changed that test, so the reservation stays — on the file, not on the glob,
    which would keep holding `conftest.py`.
    """
    glob, path = "backend/tests/*", "backend/tests/test_b.py"
    assert fleet_svc.areas_collide([glob], [path]) == []
    assert fleet_svc.reservation_covers(glob, path)
    assert fleet_svc.kept_areas([glob], [path], {}, {}) == [path]


def test_an_empty_diff_releases_every_area_and_a_missing_one_is_not_this_function():
    assert fleet_svc.kept_areas(["pkg/a.py", "pkg/b.py"], [], {}, {}) == []


def test_unknown_lines_keep_the_whole_file_and_a_placed_symbol_narrows_only_when_it_holds():
    """The code map stores no line span, so a real shrink never reaches the symbol branch.

    Injected spans prove the branch: a hunk outside the symbol, a deletion, or a symbol
    that does not collide with the file all keep the file. Narrowing that would not
    collide would free the file against someone who named it.
    """
    spans = {"pkg/a.py": [{"name": "foo", "start": 1, "end": 20}]}
    inside = {"pkg/a.py": [[3, 5]]}
    # `symbol-file` (GRPH-2609) makes the symbol collide with the file, so a placed
    # hunk narrows. A hold that does not collide would free the file, so the file stays.
    assert fleet_svc.kept_areas(["pkg/a.py"], ["pkg/a.py"], inside, spans) == ["pkg/a.py::foo"]
    assert fleet_svc.kept_areas(
        ["pkg/a.py"], ["pkg/a.py"], inside, spans, holds=lambda _s, _a: False) == ["pkg/a.py"]
    outside = {"pkg/a.py": [[100, 100]]}
    assert fleet_svc.kept_areas(
        ["pkg/a.py"], ["pkg/a.py"], outside, spans, holds=lambda _s, _a: True) == ["pkg/a.py"]
    deleted = {"pkg/a.py": [[10, 9]]}
    assert fleet_svc.kept_areas(
        ["pkg/a.py"], ["pkg/a.py"], deleted, spans, holds=lambda _s, _a: True) == ["pkg/a.py"]


def test_a_symbol_reservation_stays_when_the_line_is_unknown_and_drops_when_it_is_not():
    spans = {"pkg/a.py": [{"name": "bar", "start": 1, "end": 20}]}
    hunks = {"pkg/a.py": [[3, 5]]}
    assert fleet_svc.kept_areas(["pkg/a.py::foo"], ["pkg/a.py"], {}, {}) == ["pkg/a.py::foo"]
    assert fleet_svc.kept_areas(["pkg/a.py::foo"], ["pkg/a.py"], hunks, spans) == []
    assert fleet_svc.kept_areas(["pkg/a.py::bar"], ["pkg/a.py"], hunks, spans) == ["pkg/a.py::bar"]


def test_symbol_line_spans_are_empty_because_the_code_map_has_no_line_range(db, client, auth):
    proj, _key = _project(client, auth, "spans")
    assert fleet_svc.symbol_line_spans(db, proj, ["pkg/a.py"]) == {}
    assert fleet_svc.symbol_line_spans(db, None, ["pkg/a.py"]) == {}


# ---- the push, through the observation the supervisor posts --------------------------------


def _seated(client, auth, db, name, touchpoints):
    """An in-progress item whose wave cut it, holding every touchpoint."""
    proj, planner = _project(client, auth, name)
    agent = _agent(db, proj, 1)
    item = _item(db, proj, "the push", touchpoints)
    assert items_svc.claim_item(db, item.id, agent.id, lease_seconds=600) is not None
    _hold(db, agent.id, item, touchpoints, predicted=True)
    fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave="wave-1",
                              item_id=item.id)
    db.commit()
    return proj, planner, agent, item


def test_a_push_releases_the_file_the_diff_did_not_change(client, auth, db):
    """After the push, the other item is no longer held on the file the diff missed.

    Sabotage: skip the `apply_reservation_shrink` call in `record_observation`. This
    fails — `pkg/b.py` is still reserved and `hold_own_seats` still holds the waiter.
    `test_a_bystander_reservation_is_not_touched` stays green: that row was never this
    item's.
    """
    proj, planner, agent, item = _seated(
        client, auth, db, "shrink-push", ["pkg/a.py", "pkg/b.py"])
    waiter = _item(db, proj, "wants the missed file", ["pkg/b.py"])
    neighbour = _item(db, proj, "wants the touched file", ["pkg/a.py"])
    bystander = _item(db, proj, "unrelated", ["pkg/c.py"])
    _hold(db, agent.id, bystander, ["pkg/c.py"])
    db.commit()

    before = _cluster(db, proj, waiter.id)
    assert any(o.get("reserved") == "pkg/b.py" and o.get("by") == agent.id
               for o in before.get("soft_overlap") or [])
    assert hold_own_seats([before], {agent.id})[0]["held_by"] == ["drain-seat"]

    got = _post(client, planner, item_id=item.key, kind="build_outcome", branch="gb/shrink",
                outcome="committed", commit=HEAD,
                diff={"files": ["pkg/a.py"], "hunks": {"pkg/a.py": [[1, 4]]}})
    assert got.status_code == 200, got.text
    body = got.json()
    assert set(body["reservations_released"]) == {"pkg/b.py"}
    assert body["reservations_kept"] == ["pkg/a.py"]

    db.expire_all()
    row = db.get(Item, item.id)
    assert row.status == "in_progress"
    assert row.claimed_by == agent.id
    assert set(row.touchpoints) == {"pkg/a.py", "pkg/b.py"}
    assert _areas(db, item.id) == {"pkg/a.py"}
    assert _areas(db, bystander.id) == {"pkg/c.py"}
    kept = list(db.scalars(
        select(AreaReservation).where(AreaReservation.item_id == item.id)).all())
    assert [r.predicted for r in kept] == [True]
    assert kept[0].expires_at is not None

    after = _cluster(db, proj, waiter.id)
    assert not any(o.get("by") == agent.id for o in after.get("soft_overlap") or [])
    assert "held_by" not in hold_own_seats([after], {agent.id})[0]
    still = _cluster(db, proj, neighbour.id)
    assert any(o.get("reserved") == "pkg/a.py" and o.get("by") == agent.id
               for o in still.get("soft_overlap") or [])
    assert hold_own_seats([still], {agent.id})[0]["held_by"] == ["drain-seat"]

    listed = client.get(f"/api/items/collision-clusters?project_id={proj}", headers=auth)
    assert listed.status_code == 200, listed.text
    live = listed.json()
    print("LIVE collision-clusters", live)
    live_waiter = next(c for c in live["clusters"] if waiter.id in c["items"])
    assert not any(o.get("reserved") == "pkg/b.py" for o in live_waiter.get("soft_overlap") or [])


def test_a_bystander_reservation_is_not_touched(client, auth, db):
    proj, planner, _agent_row, item = _seated(client, auth, db, "shrink-by", ["pkg/a.py"])
    other = _agent(db, proj, 2)
    bystander = _item(db, proj, "someone else", ["pkg/c.py"])
    _hold(db, other.id, bystander, ["pkg/c.py"])
    got = _post(client, planner, item_id=item.key, kind="build_outcome", branch="gb/shrink",
                outcome="committed", commit=HEAD, diff={"files": ["pkg/a.py"]})
    assert got.status_code == 200, got.text
    assert _areas(db, bystander.id) == {"pkg/c.py"}


def test_a_committed_outcome_without_a_diff_keeps_the_reservation(client, auth, db):
    """Absent means the diff was not read. An empty list means it was read and changed nothing."""
    proj, planner, _agent_row, item = _seated(
        client, auth, db, "shrink-unread", ["pkg/a.py", "pkg/b.py"])
    unread = _post(client, planner, item_id=item.key, kind="build_outcome", branch="gb/shrink",
                   outcome="committed", commit=HEAD)
    assert unread.status_code == 200, unread.text
    assert "reservations_released" not in unread.json()
    assert _areas(db, item.id) == {"pkg/a.py", "pkg/b.py"}

    empty = _post(client, planner, item_id=item.key, kind="build_outcome", branch="gb/shrink",
                  outcome="committed", commit=HEAD, diff={"files": [], "hunks": {}})
    assert empty.status_code == 200, empty.text
    assert set(empty.json()["reservations_released"]) == {"pkg/a.py", "pkg/b.py"}
    assert empty.json()["reservations_kept"] == []
    assert _areas(db, item.id) == set()
    db.expire_all()
    assert set(db.get(Item, item.id).touchpoints) == {"pkg/a.py", "pkg/b.py"}


@pytest.mark.parametrize("outcome", ["nothing", "stranded"])
def test_a_push_that_did_not_happen_does_not_shrink(client, auth, db, outcome):
    proj, planner, _agent_row, item = _seated(
        client, auth, db, f"shrink-{outcome}", ["pkg/a.py", "pkg/b.py"])
    got = _post(client, planner, item_id=item.key, kind="build_outcome", branch="gb/shrink",
                outcome=outcome, commit=None if outcome == "nothing" else HEAD,
                diff={"files": ["pkg/a.py"]})
    assert got.status_code == 200, got.text
    assert "reservations_released" not in got.json()
    assert _areas(db, item.id) == {"pkg/a.py", "pkg/b.py"}
    db.expire_all()
    assert db.get(Item, item.id).status == "in_progress"


def test_a_released_migration_no_longer_blocks_and_a_rework_takes_it_back(
        client, auth, db, monkeypatch):
    """The hard area is the claim `claim_cluster` actually refuses (GRPH-1389).

    GRPH-2607: the migrations directory is not exclusive unless this test lists it.

    After the push missed the migration, the next item claims it. The first item still
    declares that path, so taking the reservation back is refused while the other item
    holds it — the same check, not a new lock. An ordinary file is not that refusal:
    the drain hold above is what the push releases.
    """
    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))
    proj, _planner, agent, item = _seated(
        client, auth, db, "shrink-hard", [MIGRATION, "pkg/x.py"])
    nxt = _item(db, proj, "the other migration", [MIGRATION])
    other = _agent(db, proj, 2)
    db.commit()

    blocked = fleet_svc.claim_cluster(db, agent_id=other.id, project_id=proj)
    assert nxt.id not in {i["stored_id"] for i in blocked.get("items") or []}, blocked

    shrink = fleet_svc.apply_reservation_shrink(db, item, {"files": ["pkg/x.py"], "hunks": {}})
    db.commit()
    assert MIGRATION in shrink["released"]
    assert "pkg/x.py" in shrink["kept"]

    took = fleet_svc.claim_cluster(db, agent_id=other.id, project_id=proj)
    assert nxt.id in {i["stored_id"] for i in took.get("items") or []}, took

    db.expire_all()
    row = db.get(Item, item.id)
    row.status = "next"
    row.claimed_by = None
    row.claimed_at = None
    db.commit()
    third = _agent(db, proj, 3)
    again = fleet_svc.claim_cluster(db, agent_id=third.id, project_id=proj)
    assert item.id not in {i["stored_id"] for i in again.get("items") or []}, again
    db.expire_all()
    assert MIGRATION in (db.get(Item, item.id).touchpoints or [])


def test_reclaiming_reserves_the_touchpoints_again_including_the_file_the_push_released(
        client, auth, db):
    proj, _planner, agent, item = _seated(
        client, auth, db, "shrink-retake", ["pkg/a.py", "pkg/b.py"])
    fleet_svc.apply_reservation_shrink(db, item, {"files": ["pkg/a.py"], "hunks": {}})
    fleet_svc.release_reservations(db, item_id=item.id)
    db.expire_all()
    row = db.get(Item, item.id)
    row.status = "next"
    row.claimed_by = None
    row.claimed_at = None
    db.commit()

    got = fleet_svc.claim_cluster(db, agent_id=agent.id, project_id=proj)
    assert item.id in {i["stored_id"] for i in got.get("items") or []}, got
    assert _areas(db, item.id) >= {"pkg/a.py", "pkg/b.py"}
