"""Contribution methods — who may change it (GRPH-3555, P170).

A signed-in owner or admin of the project changes a repository's contribution method; an
agent API key can read it and cannot write it, and the refusal says a signed-in owner or
admin can.

Sabotage:
(a) delete the API-key branch in `_contribution_person` -> the API-key write refusal test
    fails (the key is answered 401 instead of 403 naming the rule).
(b) drop "a signed-in owner or admin can" from the refusal -> the message test fails.
(c) drop the `project_role` owner/admin check in `set_contribution` -> the member test fails.
(d) drop the `key_readable_ids` reach check in `get_contributions` -> the key reading another
    project answers 200 instead of 404.
(e) let `get_contributions` return `list_for_project` without reading the named repository
    as `own` -> the no-row-reads-as-own test fails.
"""
from __future__ import annotations

import pytest

from app.errors import Validation
from app.services import contributions as contrib

REPO = "github.com/acme/app"
TARGET = "github.com/upstream/project"
SEED_PW = "graphban"


def _login(client, email):
    r = client.post("/api/auth/login", json={"email": email, "password": SEED_PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _member(client, uid="u_contrib_member", role="member", project_id="core"):
    from app.db import SessionLocal
    from app.models import Membership, User
    from app.security.passwords import hash_password

    db = SessionLocal()
    try:
        db.add(User(id=uid, name=uid, handle=uid, email=f"{uid}@example.com", initials="X",
                    password_hash=hash_password(SEED_PW)))
        db.flush()
        db.add(Membership(user_id=uid, project_id=project_id, role=role, access="write"))
        db.commit()
    finally:
        db.close()
    return _login(client, f"{uid}@example.com")


def _key(client, auth, project_id="core", scopes=("read", "write")):
    r = client.post("/api/api-keys", json={"name": "contrib-agent", "project_id": project_id,
                                           "scopes": list(scopes)}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["plaintext"]


def _fork_body(repo=REPO):
    return {
        "repo": repo,
        "method": "fork",
        "target_repo": TARGET,
        "target_branch": "trunk",
        "auto_merge": True,
        "never_sent_paths": ["vendor/", "*.lock"],
    }


def test_owner_sets_and_reads_a_contribution_method(client, auth):
    r = client.put("/api/projects/core/contributions", json=_fork_body(), headers=auth)
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved == {
        "repo": REPO,
        "method": "fork",
        "target_repo": TARGET,
        "target_branch": "trunk",
        "auto_merge": True,
        "never_sent_paths": ["vendor/", "*.lock"],
    }

    one = client.get("/api/projects/core/contributions", params={"repo": REPO}, headers=auth)
    assert one.status_code == 200, one.text
    assert one.json() == {"contributions": [saved]}

    listed = client.get("/api/projects/core/contributions", headers=auth)
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"contributions": [saved]}

    from app.db import SessionLocal

    db = SessionLocal()
    try:
        assert contrib.read(db, "core", REPO) == saved
    finally:
        db.close()


def test_a_contribution_change_records_an_event(client, auth):
    r = client.put("/api/projects/core/contributions", json=_fork_body(), headers=auth)
    assert r.status_code == 200, r.text
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Event

    db = SessionLocal()
    try:
        actions = list(db.scalars(select(Event.action).where(
            Event.project_id == "core", Event.action == "update_contribution")))
    finally:
        db.close()
    assert actions == ["update_contribution"]


def test_an_admin_can_change_it(client, auth):
    dana = _login(client, "dana@ascme-labs.com")  # seeded admin on core
    r = client.put("/api/projects/core/contributions", json={
        "repo": REPO, "method": "follow", "target_repo": TARGET,
    }, headers=dana)
    assert r.status_code == 200, r.text
    assert r.json()["method"] == "follow"


def test_a_member_who_is_not_owner_or_admin_can_read_but_not_write(client, auth):
    member = _member(client)
    read = client.get("/api/projects/core/contributions", params={"repo": REPO},
                      headers=member)
    assert read.status_code == 200, read.text
    assert read.json()["contributions"][0]["method"] == "own"

    r = client.put("/api/projects/core/contributions", json=_fork_body(), headers=member)
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "project.contribution_owner_or_admin"
    assert "signed-in owner or admin can" in r.json()["detail"]

    from app.db import SessionLocal

    db = SessionLocal()
    try:
        assert contrib.read(db, "core", REPO)["method"] == "own"
    finally:
        db.close()


def test_no_row_reads_as_own_over_http(client, auth):
    r = client.get("/api/projects/core/contributions", params={"repo": REPO}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json() == {"contributions": [{
        "repo": REPO,
        "method": "own",
        "target_repo": None,
        "target_branch": None,
        "auto_merge": False,
        "never_sent_paths": [],
    }]}


def test_an_api_key_can_read_the_setting(client, auth):
    key = _key(client, auth, scopes=("read",))
    for headers in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = client.get("/api/projects/core/contributions", params={"repo": REPO},
                       headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["contributions"][0]["method"] == "own"

        listed = client.get("/api/projects/core/contributions", headers=headers)
        assert listed.status_code == 200, listed.text
        assert listed.json() == {"contributions": []}


def test_an_api_key_that_tries_to_change_the_setting_is_refused(client, auth):
    """Acceptance: an API key is refused, and the refusal says a signed-in owner or admin can."""
    key = _key(client, auth)
    for headers in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = client.put("/api/projects/core/contributions", json=_fork_body(), headers=headers)
        assert r.status_code == 403, (headers, r.status_code, r.text)
        assert r.json()["rule_id"] == "project.contribution_owner_or_admin"
        assert "signed-in owner or admin can" in r.json()["detail"]

    from app.db import SessionLocal

    db = SessionLocal()
    try:
        assert contrib.read(db, "core", REPO)["method"] == "own"
    finally:
        db.close()


def test_a_key_for_another_project_cannot_read_it(client, auth):
    other = client.post("/api/projects", json={"name": "Other project"}, headers=auth)
    assert other.status_code == 201, other.text
    key = _key(client, auth)
    r = client.get(f"/api/projects/{other.json()['id']}/contributions",
                   headers={"X-API-Key": key})
    assert r.status_code == 404, r.text


def test_unknown_method_and_a_self_target_are_refused_with_422(client, auth):
    bad_method = client.put("/api/projects/core/contributions",
                            json={"repo": REPO, "method": "fast-forward"}, headers=auth)
    assert bad_method.status_code == 422, bad_method.text
    assert "fast-forward" in bad_method.text

    self_target = client.put("/api/projects/core/contributions", json={
        "repo": REPO, "method": "fork", "target_repo": REPO,
    }, headers=auth)
    assert self_target.status_code == 422, self_target.text
    assert "itself" in self_target.text

    from app.db import SessionLocal

    db = SessionLocal()
    try:
        assert contrib.read(db, "core", REPO)["method"] == "own"
    finally:
        db.close()


def test_service_still_owns_method_validation():
    # The API route delegates every rule to services/contributions, not a copy here.
    assert "fast-forward" not in contrib.METHODS
    with pytest.raises(Validation):
        contrib.set_contribution(None, "core", REPO, method="fast-forward")
