"""GRPH-2538: a synced PRD's grill takes the console hold, and a 409 grill_held stops it."""
import pytest

from app.models import SyncLink, SyncProject
from app.security import secrets
from app.services import prds as prd_svc
from app.services import project_sync_client as psc
from tests.project_sync_fake import FakeConsole

CONSOLE = "https://console.example"
ADA, BEA = "gb_dep_HOLD_ADA_0a1", "gb_dep_HOLD_BEA_0b2"
PROJECT = "cp_hold_1"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def fake(monkeypatch):
    console = FakeConsole()
    console.add_deployment(ADA, engineer="eng-ada", label="Ada")
    console.add_deployment(BEA, engineer="eng-bea", label="Bea")
    console.specs.reach(PROJECT, ADA, BEA)
    # create_prd on a linked box asks the console for the id (GRPH-2537) with no
    # transport of its own, so the client itself has to be stubbed, not just the
    # calls that pass one.
    console.install(monkeypatch)
    return console


def _link(db, token):
    row = db.get(SyncLink, "instance")
    if row is None:
        row = SyncLink(id="instance", console_url=CONSOLE, cloud_url=CONSOLE)
        db.add(row)
    row.token_enc = secrets.encrypt(token)
    db.commit()


@pytest.fixture()
def synced(db, fake):
    # Minted before the link and pushed at link time: the seeded core already holds
    # PRD-1..3, and the fake allocator starts at PRD-1, so a create against the linked
    # fake would clash with the seed. These tests are about the hold, not allocation.
    prd = prd_svc.create_prd(db, title="Held", project_id="core", body="## Problem\nx\n")
    _link(db, ADA)
    db.add(SyncProject(local_project_id="core", cloud_project_id=PROJECT))
    db.commit()
    body = "## Problem\nx\n"
    psc.push_spec(db, project=PROJECT, doc_id=prd.id, base_hash=psc.derive_base_hash(body, None),
                  parent_hash=None, body=body, grill_state="in_progress",
                  transport=fake.transport())
    return prd


def test_grill_takes_the_hold(db, fake, synced):
    prd_svc.grill_questions(db, synced.id, transport=fake.transport())
    assert fake.specs.spec(PROJECT, synced.id).hold is not None


def test_held_by_another_box_names_the_holder_and_does_not_retry(db, fake, synced):
    _link(db, BEA)
    psc.take_grill_hold(db, project=PROJECT, doc_id=synced.id, transport=fake.transport())
    _link(db, ADA)
    before = len(fake.requests)
    with pytest.raises(prd_svc.GrillHeld) as held:
        prd_svc.grill_questions(db, synced.id, transport=fake.transport())
    assert "Bea" in str(held.value)
    posts = [r for r in fake.requests[before:] if r["method"] == "POST"]
    assert len(posts) == 1, "the hold is asked for once"


def test_unsynced_prd_is_grilled_without_a_console_call(db, fake):
    prd = prd_svc.create_prd(db, title="Local", project_id="core", body="## Problem\nx\n")
    prd_svc.grill_questions(db, prd.id, transport=fake.transport())
    assert fake.requests == []
