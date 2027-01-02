"""Person independence beside agent independence (GRPH-P97 §2, GRPH-3122)."""
from __future__ import annotations

import pytest

from app.models import Agent, ApiKey, Item, Project, User
from app.services import items as items_svc
from app.services import keys as keys_svc
from app.services import person_independence as pi


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(db):
    db.add(Project(id="pind", name="Pind", tag="PI"))
    db.commit()
    return "pind"


def _user(db, uid):
    db.add(User(id=uid, name=uid.title(), handle=uid, email=f"{uid}@x.test", password_hash="x"))
    db.commit()
    return uid


def _key(db, uid, kid):
    db.add(ApiKey(id=kid, user_id=uid, name=kid, prefix=kid, hashed_key=f"h-{kid}"))
    db.commit()
    return kid


def _agent(db, project_id, key_id):
    stored_id, number = keys_svc.mint(db, project_id, "agent")
    db.add(Agent(id=stored_id, number=number, project_id=project_id, api_key_id=key_id))
    db.commit()
    return stored_id


def _item(db, project_id, built_by, reviewed_by=None):
    item = items_svc.create_item(db, project_id=project_id, title="a change")
    item.built_by = built_by
    item.reviewed_by = reviewed_by
    db.commit()
    db.refresh(item)
    return item


def _owner_close(db, item, uid):
    """The receipt `items.owner_close` writes, appended as it appends it."""
    item.evidence = items_svc.append_evidence(item.evidence, [{
        "kind": "attestation", "adapter": items_svc.OWNER_CLOSE_ADAPTER, "commit": "abc1234",
        "predicates": [
            {"name": "on_base", "passed": True, "detail": "owner closed as merged at abc1234"},
            {"name": "owner_close", "passed": True,
             "detail": f"closed by {uid} ({uid}), not a model sign-off"},
        ]}])
    db.commit()
    db.refresh(item)


def test_same_user_on_two_keys_is_no_second_person_though_agents_differ(db, proj):
    alex = _user(db, "alex")
    builder = _agent(db, proj, _key(db, alex, "k1"))
    reviewer = _agent(db, proj, _key(db, alex, "k2"))
    item = _item(db, proj, builder, reviewer)

    out = pi.participation(db, item)
    assert out["agent_independence"]["passed"] is True
    person = out["person_independence"]
    assert person["result"] == pi.NO_SECOND_PERSON
    assert person["passed"] is False


def test_one_person_without_recorded_pr_approvals_carries_the_note(db, proj):
    alex = _user(db, "alex")
    builder = _agent(db, proj, _key(db, alex, "k1"))
    item = _item(db, proj, builder, _agent(db, proj, "k1"))

    person = pi.person_independence(db, item)
    assert person["result"] == pi.NO_SECOND_PERSON
    assert person["notes"] == [pi.PR_APPROVALS_UNRECORDED_NOTE]
    # Recorded (even as empty), the note goes: the box knows there were none.
    assert pi.person_independence(db, item, pr_approvals=[])["notes"] == []


def test_a_reviewer_on_another_users_key_is_a_second_person(db, proj):
    builder = _agent(db, proj, _key(db, _user(db, "alex"), "k1"))
    reviewer = _agent(db, proj, _key(db, _user(db, "sam"), "k2"))
    item = _item(db, proj, builder, reviewer)

    person = pi.person_independence(db, item)
    assert person["result"] == pi.SECOND_PERSON
    assert person["passed"] is True
    assert person["person"]["user_id"] == "sam"
    assert reviewer in person["acted"]


def test_an_owner_close_by_another_user_is_a_second_person(db, proj):
    alex = _user(db, "alex")
    _user(db, "sam")
    builder = _agent(db, proj, _key(db, alex, "k1"))
    item = _item(db, proj, builder)
    _owner_close(db, item, "sam")

    person = pi.person_independence(db, item)
    assert person["result"] == pi.SECOND_PERSON
    assert person["person"]["user_id"] == "sam"
    assert "owner" in person["acted"]


def test_an_owner_close_by_the_builders_own_user_is_not(db, proj):
    alex = _user(db, "alex")
    item = _item(db, proj, _agent(db, proj, _key(db, alex, "k1")))
    _owner_close(db, item, "alex")
    assert pi.person_independence(db, item)["result"] == pi.NO_SECOND_PERSON


def test_the_owner_close_detail_format_is_the_one_owner_close_writes(db, proj):
    """Pins the parse to the writer: if `owner_close` rewords its detail, this fails."""
    alex = _user(db, "alex")
    _user(db, "sam")
    item = _item(db, proj, _agent(db, proj, _key(db, alex, "k1")))
    item.status = "review"
    db.commit()
    items_svc.owner_close(db, item.id, closer={"id": "sam", "handle": "sam", "name": "Sam"},
                          commit="abcdef1")
    db.refresh(item)
    assert pi._owner_closers(item) == ["sam"]


def test_an_agent_with_no_key_is_unresolvable(db, proj):
    builder = _agent(db, proj, None)
    item = _item(db, proj, builder)
    person = pi.person_independence(db, item)
    assert person["result"] == pi.PERSON_UNRESOLVABLE
    assert person["passed"] is False


def test_a_reviewer_with_no_key_is_unresolvable_not_no_second_person(db, proj):
    builder = _agent(db, proj, _key(db, _user(db, "alex"), "k1"))
    item = _item(db, proj, builder, _agent(db, proj, None))
    assert pi.person_independence(db, item)["result"] == pi.PERSON_UNRESOLVABLE


def test_an_item_with_no_built_by_is_builder_unrecorded(db, proj):
    reviewer = _agent(db, proj, _key(db, _user(db, "sam"), "k2"))
    item = _item(db, proj, None, reviewer)
    person = pi.person_independence(db, item)
    assert person["result"] == pi.BUILDER_UNRECORDED
    assert person["passed"] is False


def test_a_revoked_key_still_resolves_to_its_user(db, proj):
    from datetime import datetime, timezone

    builder = _agent(db, proj, _key(db, _user(db, "alex"), "k1"))
    reviewer_key = _key(db, _user(db, "sam"), "k2")
    reviewer = _agent(db, proj, reviewer_key)
    key = db.get(ApiKey, reviewer_key)
    key.revoked_at = datetime.now(timezone.utc)
    key.revoked_act = "person"
    db.commit()
    item = _item(db, proj, builder, reviewer)

    person = pi.person_independence(db, item)
    assert person["result"] == pi.SECOND_PERSON
    assert person["person"]["user_id"] == "sam"


def test_a_key_whose_user_was_deleted_is_unresolvable(db, proj, monkeypatch):
    builder = _agent(db, proj, _key(db, _user(db, "alex"), "k1"))
    item = _item(db, proj, builder, _agent(db, proj, _key(db, _user(db, "sam"), "k2")))
    real_get = db.get

    def get(model, ident, *a, **kw):
        # The FK keeps a live row from losing its user, so deletion is modelled at the read.
        if model is User and ident == "sam":
            return None
        return real_get(model, ident, *a, **kw)

    monkeypatch.setattr(db, "get", get)
    person = pi.person_independence(db, item)
    assert person["result"] == pi.PERSON_UNRESOLVABLE
    assert "deleted" in person["detail"]


def test_a_recorded_pr_approval_by_another_user_is_a_second_person(db, proj):
    alex = _user(db, "alex")
    _user(db, "sam")
    item = _item(db, proj, _agent(db, proj, _key(db, alex, "k1")))
    person = pi.person_independence(db, item, pr_approvals=[{"login": "sam-gh", "user_id": "sam"}])
    assert person["result"] == pi.SECOND_PERSON
    assert "sam-gh" in person["acted"]


def test_the_read_writes_nothing(db, proj):
    """No sign-off, merge or close is refused because of this result: it never touches state."""
    alex = _user(db, "alex")
    builder = _agent(db, proj, _key(db, alex, "k1"))
    item = _item(db, proj, builder, _agent(db, proj, _key(db, alex, "k2")))
    before = (item.status, list(item.evidence or []), item.reviewed_by)
    pi.participation(db, item)
    assert not db.dirty and not db.new
    db.refresh(item)
    assert (item.status, list(item.evidence or []), item.reviewed_by) == before
    assert db.get(Item, item.id) is not None
