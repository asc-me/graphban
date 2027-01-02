"""Who can approve a release story, and what approval covers (GRPH-3762, P177).

Sabotage: drop the `isinstance(principal, User)` check in `_person_check`, or the role check
there, or skip `clear_approval` in `edit_card`, or let `package` return an unapproved draft, or
stop ignoring `security_confirmed` sent with a saved card, or call anything but
`rules.require_approvable` in `approve`; the matching test fails.
"""
from __future__ import annotations

import pytest

from app.models import ReleaseStoryDraft
from app.services import release_story_approval as appr
from app.services import release_story_runs as runs

from tests.test_arbiter_key import db, proj, other_proj  # noqa: F401 - fixtures
from tests.test_release_story_runs import VERSION, _items, _quiet_card


def _draft(db, proj, monkeypatch, **extra):
    keys = _items(db, proj, 1, monkeypatch)
    from app.services import release_story_draft as rsd

    monkeypatch.setattr(rsd, "release_source_texts", lambda *_a, **_k: {})
    card = {**_quiet_card(keys[0]), "title": "Ready"}
    row = ReleaseStoryDraft(project_id=proj, version=VERSION, state="ready", cards=[card],
                            edited=[], commits=[], **extra)
    db.add(row)
    db.commit()
    return keys[0], f"/api/projects/{proj}/releases/{VERSION}/draft"


def test_an_access_key_cannot_approve_confirm_or_remove(client, auth, proj, db, monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    rw = client.post("/api/api-keys", json={"name": "rw", "project_id": proj,
                                            "scopes": ["read", "write"]},
                     headers=auth).json()["plaintext"]
    h = {"X-API-Key": rw}
    for path in ("/approve", f"/cards/{key}/confirm-security", f"/cards/{key}/remove-security"):
        assert client.post(url + path, headers=h).status_code == 403
    assert db.query(ReleaseStoryDraft).one().approved_at is None


def test_a_member_who_is_not_owner_or_admin_cannot_approve(client, auth, proj, db, monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    from app.security import authz

    monkeypatch.setattr(authz, "project_role", lambda *_a, **_k: "member")
    for path in ("/approve", f"/cards/{key}/confirm-security", f"/cards/{key}/remove-security"):
        assert client.post(url + path, headers=auth).status_code == 403


def test_an_owner_approves_and_an_edit_removes_the_approval(client, auth, proj, db, monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    got = client.post(url + "/approve", headers=auth)
    assert got.status_code == 200, got.text
    assert got.json()["approved"] is True
    mine = {**_quiet_card(key), "title": "Changed"}
    assert client.put(url + "/card", json={"card": mine}, headers=auth).json()["approved"] is False


def test_an_edit_after_the_page_is_out_leaves_the_approved_page(client, auth, proj, db,
                                                               monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    client.post(url + "/approve", headers=auth)
    appr.mark_out(db, proj, VERSION)
    mine = {**_quiet_card(key), "group": "New", "title": "Changed after"}
    got = client.put(url + "/card", json={"card": mine}, headers=auth).json()
    assert got["approved"] is True and got["out"] is True
    db.expire_all()
    assert appr.package(db, proj, VERSION)[0]["title"] == "Ready"
    # a new approval replaces it
    client.post(url + "/approve", headers=auth)
    db.expire_all()
    assert appr.package(db, proj, VERSION)[0]["title"] == "Changed after"


def test_the_first_step_stops_after_the_draft_and_packaging_needs_approval(
        client, auth, proj, db, monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    assert client.get(url, headers=auth).json()["approved"] is False
    with pytest.raises(appr.NotApproved):
        appr.package(db, proj, VERSION)
    client.post(url + "/approve", headers=auth)
    db.expire_all()
    assert len(appr.package(db, proj, VERSION)) == 1


def test_saving_a_card_ignores_a_confirmation_or_removal_record(client, auth, proj, db,
                                                                monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    mine = {**_quiet_card(key), "security_confirmed": "abc", "security_removed_by": "someone"}
    got = client.put(url + "/card", json={"card": mine}, headers=auth).json()
    assert "security_confirmed" not in got["cards"][0]
    assert "security_removed_by" not in got["cards"][0]


def test_confirming_and_removing_are_their_own_calls(client, auth, proj, db, monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    row = db.query(ReleaseStoryDraft).one()
    row.cards = [{**row.cards[0], "security": True}]
    db.commit()
    got = client.post(f"{url}/cards/{key}/confirm-security", headers=auth).json()
    assert got["cards"][0]["security_confirmed"]
    got = client.post(f"{url}/cards/{key}/remove-security", headers=auth).json()
    assert "security" not in got["cards"][0] and got["cards"][0]["security_removed_by"]


def test_saving_a_card_keeps_the_order_a_person_set(client, auth, proj, db, monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    mine = {**_quiet_card(key), "group": "New", "title": "Ready", "order": 7}
    got = client.put(url + "/card", json={"card": mine}, headers=auth)
    assert got.status_code == 200, got.text
    assert got.json()["cards"][0]["order"] == 7


def test_package_offer_names_why_there_is_no_approved_page(client, auth, proj, db, monkeypatch):
    url = f"/api/projects/{proj}/releases/{VERSION}/draft"
    assert client.get(url + "/package", headers=auth).json() == {
        "packaged": False, "reason": "no_draft", "cards": []}
    _draft(db, proj, monkeypatch)
    assert client.get(url + "/package", headers=auth).json()["reason"] == "not_approved"
    row = db.query(ReleaseStoryDraft).one()
    row.state = "failed"
    db.commit()
    assert client.get(url + "/package", headers=auth).json()["reason"] == "failed"
    from datetime import datetime, timezone

    row.state = "running"
    row.heartbeat_at = datetime.now(timezone.utc)
    db.commit()
    assert client.get(url + "/package", headers=auth).json()["reason"] == "no_answer"
    row.state = "ready"
    db.commit()
    client.post(url + "/approve", headers=auth)
    got = client.get(url + "/package", headers=auth).json()
    assert got["packaged"] is True and len(got["cards"]) == 1
    assert client.post(url + "/out", headers=auth).json()["out"] is True


def test_saving_runs_edit_card_and_approving_runs_require_approvable(client, auth, proj, db,
                                                                      monkeypatch):
    key, url = _draft(db, proj, monkeypatch)
    from app.services import release_story_rules as rules

    seen = []
    real_e, real_r = rules.edit_card, rules.require_approvable
    monkeypatch.setattr(rules, "edit_card", lambda *a, **k: seen.append("edit") or real_e(*a, **k))
    monkeypatch.setattr(rules, "require_approvable",
                        lambda *a, **k: seen.append("approve") or real_r(*a, **k))
    client.put(url + "/card", json={"card": {**_quiet_card(key), "title": "X"}}, headers=auth)
    client.post(url + "/approve", headers=auth)
    assert seen == ["edit", "approve"]
