"""GRPH-2539: the grill hold per the contract (§8) — rebaseline takes it, a lost hold is
taken again before the next grill push, and a refusal never loses the local change."""
import pytest

from app.models import SyncLink, SyncProject
from app.security import secrets
from app.services import prds as prd_svc
from app.services import project_sync_client as psc
from tests.prd_approve import ensure_acceptance
from tests.project_sync_fake import FakeConsole

CONSOLE = "https://console.example"
ADA, BEA = "gb_dep_LOST_ADA_0a1", "gb_dep_LOST_BEA_0b2"
PROJECT = "cp_lost_1"
BODY = ("# Spec\n\n## Problem\n\nx\n\n## Goals\n\ny\n\n"
        "## Acceptance\n\n- Goals: built as the section says.\n")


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


def _push(db, fake, prd, body, parent, grill_state):
    base = psc.derive_base_hash(body, parent)
    return base, psc.push_spec(db, project=PROJECT, doc_id=prd.id, base_hash=base,
                               parent_hash=parent, body=body, grill_state=grill_state,
                               transport=fake.transport())


@pytest.fixture()
def synced(db, fake):
    # Minted before the link and pushed at link time: the seeded core already holds
    # PRD-1..3, and the fake allocator starts at PRD-1, so a create against the linked
    # fake would clash with the seed. These tests are about the hold, not allocation.
    prd = prd_svc.create_prd(db, title="Lost", project_id="core", body=BODY)
    _link(db, ADA)
    db.add(SyncProject(local_project_id="core", cloud_project_id=PROJECT))
    db.commit()
    base, res = _push(db, fake, prd, BODY, None, "in_progress")
    assert res.status == "ok"
    prd._console_base = base
    return prd


def _row(db, fake, prd):
    pulled = psc.pull_specs(db, project=PROJECT, transport=fake.transport())
    return next(r for r in pulled.specs if r["doc_id"] == prd.id)


def test_a_hold_released_in_the_console_shows_on_the_next_pull(db, fake, synced):
    prd_svc.take_grill_hold(db, synced, transport=fake.transport())
    assert prd_svc.grill_hold_lost(_row(db, fake, synced)) is False
    fake.specs.admin_release(PROJECT, synced.id)
    assert prd_svc.grill_hold_lost(_row(db, fake, synced)) is True


def test_grill_not_held_takes_the_hold_again_and_the_push_lands(db, fake, synced):
    prd_svc.take_grill_hold(db, synced, transport=fake.transport())
    fake.specs.admin_release(PROJECT, synced.id)
    body = BODY + "\nanswered\n"
    base = psc.derive_base_hash(body, synced._console_base)
    res = prd_svc.push_grill(db, synced, base_hash=base, parent_hash=synced._console_base,
                             body=body, grill_state="complete", transport=fake.transport())
    assert res.status == "ok" and res.stored is True
    spec = fake.specs.spec(PROJECT, synced.id)
    assert spec.latest.body == body and spec.frozen
    assert spec.hold is None, "a complete push from the holder releases the hold"
    refused = [r for r in fake.specs.refusals if r[3].get("detail") == "grill_not_held"]
    assert len(refused) == 1


def test_another_box_took_it_meanwhile_names_them_and_loses_nothing(db, fake, synced):
    _link(db, BEA)
    psc.take_grill_hold(db, project=PROJECT, doc_id=synced.id, transport=fake.transport())
    _link(db, ADA)
    body_before = synced.body
    body = BODY + "\nmine\n"
    base = psc.derive_base_hash(body, synced._console_base)
    with pytest.raises(prd_svc.GrillHeld) as held:
        prd_svc.push_grill(db, synced, base_hash=base, parent_hash=synced._console_base,
                           body=body, grill_state="complete", transport=fake.transport())
    assert "Bea" in str(held.value)
    db.refresh(synced)
    assert synced.body == body_before, "the local PRD is untouched by the refusal"
    assert fake.specs.spec(PROJECT, synced.id).latest.body == BODY


def test_a_frozen_spec_is_not_held(db, fake, synced):
    body = BODY + "\nfrozen\n"
    base, res = _push(db, fake, synced, body, synced._console_base, "in_progress")
    assert res.status == "ok"
    fake.specs.console_edit(PROJECT, synced.id, body=body + "\ndone\n", grill_state="complete")
    row = _row(db, fake, synced)
    assert row["frozen"] and prd_svc.grill_hold_lost(row) is False
    before = len(fake.requests)
    res = prd_svc.push_grill(db, synced, base_hash=psc.derive_base_hash("z", base),
                             parent_hash=row["latest"]["base_hash"], body="z",
                             grill_state="complete", transport=fake.transport())
    assert res.status == "refused" and res.reason == "spec_frozen"
    assert fake.specs.spec(PROJECT, synced.id).hold is None
    assert not [r for r in fake.requests[before:] if r["path"].endswith("/grill-hold")], \
        "spec_frozen does not take the hold"


def _approve(db, prd):
    prd_svc.record_grill_turns(db, prd.id, [{"role": "user", "text": "Answer."}])
    ensure_acceptance(db, prd)
    for name in prd_svc.DIMENSIONS:
        prd_svc.set_dimension(db, prd.id, name, "resolved")
    prd_svc.sync_status(db, prd)
    return prd


def test_rebaseline_of_a_frozen_prd_takes_the_hold(db, fake, synced):
    _approve(db, synced)
    prd_svc.request_rebaseline(db, synced, reason_type="learning", reason="We learned.",
                               requested_by="user:1", transport=fake.transport())
    assert fake.specs.spec(PROJECT, synced.id).hold is not None
    assert synced.status == "review"


def test_rebaseline_held_by_another_box_changes_nothing(db, fake, synced):
    _approve(db, synced)
    status = synced.status
    _link(db, BEA)
    psc.take_grill_hold(db, project=PROJECT, doc_id=synced.id, transport=fake.transport())
    _link(db, ADA)
    with pytest.raises(prd_svc.GrillHeld) as held:
        prd_svc.request_rebaseline(db, synced, reason_type="learning", reason="We learned.",
                                   requested_by="user:1", transport=fake.transport())
    assert "Bea" in str(held.value)
    db.refresh(synced)
    assert synced.status == status and not synced.pending_rebaseline
