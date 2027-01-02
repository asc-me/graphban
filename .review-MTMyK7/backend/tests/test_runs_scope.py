"""Runs name and scope (GRPH-2224): a default-tagged run is named by its scope, and a run
opened scope-less takes the scope of its first later seat that carries one.

Sabotage: drop the `elif kind and run.scope_kind is None` branch in `runs.open_for_seat`
(scope set only at open again) and `test_scopeless_run_takes_a_later_line_seats_scope` fails.
"""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Membership, Run
from app.services import fleet as fleet_svc
from app.services import prds as prds_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "RunsScope"}, headers=auth).json()["id"]


def _prd(db, proj, title):
    p = prds_svc.create_prd(db, title=title, project_id=proj)
    p.created_by = db.query(Membership).filter(
        Membership.project_id == proj, Membership.role == "owner").first().user_id
    db.commit()
    return p


@pytest.fixture()
def prd(db, proj):
    return _prd(db, proj, "Scope me")


def _mint(db, proj, *, wave="wave", minter="GRPH-A1", prd_id=None, line_id=None):
    return fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave=wave,
                                     minted_by=minter, prd_id=prd_id, line_id=line_id)[0]


def _runs(db, proj):
    db.expire_all()
    return db.query(Run).filter(Run.project_id == proj).all()


def test_default_wave_tag_names_the_run_by_its_prd(db, proj, prd):
    _mint(db, proj, prd_id=prd.id)
    [run] = _runs(db, proj)
    assert (run.name, run.scope_kind, run.scope_id) == (f"prd:{prd.id}", "prd", prd.id)


def test_two_default_tagged_prd_drains_are_two_named_runs(db, proj, prd):
    other = _prd(db, proj, "Other")
    _mint(db, proj, prd_id=prd.id)
    _mint(db, proj, prd_id=other.id)
    assert sorted(r.name for r in _runs(db, proj)) == sorted([f"prd:{prd.id}", f"prd:{other.id}"])


def test_a_non_default_wave_tag_still_names_the_run(db, proj, prd):
    _mint(db, proj, wave="nightly", prd_id=prd.id)
    [run] = _runs(db, proj)
    assert (run.name, run.scope_kind, run.scope_id) == ("nightly", "prd", prd.id)


def test_scopeless_run_takes_a_later_line_seats_scope(db, proj):
    a = _mint(db, proj)
    [run] = _runs(db, proj)
    assert (run.name, run.scope_kind, run.scope_id) == ("unscoped", None, None)
    b = _mint(db, proj, line_id="GRPH-L1")
    c = _mint(db, proj)  # a later scope-less seat still joins the same drain
    [run] = _runs(db, proj)
    assert a.run_id == b.run_id == c.run_id == run.id
    assert (run.name, run.scope_kind, run.scope_id) == ("line:GRPH-L1", "line", "GRPH-L1")


def test_scopeless_tagged_run_takes_scope_and_keeps_its_tag(db, proj):
    _mint(db, proj, wave="lines")
    _mint(db, proj, wave="lines", line_id="GRPH-L1")
    [run] = _runs(db, proj)
    assert (run.name, run.scope_kind, run.scope_id) == ("lines", "line", "GRPH-L1")


def test_a_scoped_run_is_not_changed_by_a_seat_with_another_scope(db, proj, prd):
    a = _mint(db, proj, wave="nightly", prd_id=prd.id)
    b = _mint(db, proj, wave="nightly", line_id="GRPH-L1")
    [run] = _runs(db, proj)
    assert a.run_id == b.run_id
    assert (run.name, run.scope_kind, run.scope_id) == ("nightly", "prd", prd.id)


def test_default_tagged_scoped_run_is_not_rescoped_by_another_scope(db, proj, prd):
    a = _mint(db, proj, prd_id=prd.id)
    b = _mint(db, proj, line_id="GRPH-L1")
    by_id = {r.id: r for r in _runs(db, proj)}
    assert a.run_id != b.run_id
    assert (by_id[a.run_id].scope_kind, by_id[a.run_id].scope_id) == ("prd", prd.id)
    assert by_id[b.run_id].name == "line:GRPH-L1"
