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
        "target_state": "unknown",
        "target_checked_at": None,
        "target_can_open_pr": None,
        "branches": [],
        "last_look": None,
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


@pytest.mark.parametrize("method", ["fork", "follow", "shared"])
@pytest.mark.parametrize("stored_own", [False, True])
def test_tracking_defaults_to_automatic_updates_and_keeps_an_opt_out(
        client, auth, method, stored_own):
    path = "/api/projects/core/contributions"
    if stored_own:
        own = client.put(path, json={"repo": REPO, "method": "own"}, headers=auth)
        assert own.status_code == 200, own.text
        assert own.json()["auto_merge"] is False
    body = {"repo": REPO, "method": method, "target_repo": REPO if method == "shared" else TARGET}
    created = client.put(path, json=body, headers=auth)
    assert created.status_code == 200, created.text
    assert created.json()["auto_merge"] is True
    disabled = client.put(path, json={**body, "auto_merge": False}, headers=auth)
    assert disabled.json()["auto_merge"] is False
    changed = client.put(path, json={**body, "target_branch": "release"}, headers=auth)
    assert changed.json()["auto_merge"] is False
    stored = client.get(path, params={"repo": REPO}, headers=auth).json()["contributions"][0]
    assert stored["auto_merge"] is False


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
        "target_state": "unknown",
        "target_checked_at": None,
        "target_can_open_pr": None,
        "branches": [],
        "last_look": None,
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


def test_a_watcher_reports_an_unreadable_target_and_its_time(client, auth):
    """Acceptance: a refused GitHub login reports the target unreadable, with the time."""
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    checked = "2027-01-01T12:00:00+00:00"
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": False,
                          "checked_at": checked},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["target_state"] == "unreadable"
    assert saved["target_checked_at"] == checked

    read = client.get("/api/projects/core/contributions", params={"repo": REPO}, headers=auth)
    assert read.status_code == 200, read.text
    assert read.json()["contributions"][0]["target_state"] == "unreadable"
    assert read.json()["contributions"][0]["target_checked_at"] == checked

    later = "2027-01-01T12:30:00+00:00"
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": True,
                          "checked_at": later},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    assert r.json()["target_state"] == "readable"
    assert r.json()["target_checked_at"] == later


def test_a_target_report_cannot_carry_a_login(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": True,
                          "login": "person", "token": "secret"},
                    headers={"X-API-Key": key})
    assert r.status_code == 422, r.text


def test_a_target_report_needs_write_reach_and_a_target(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    read_key = _key(client, auth, scopes=("read",))
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": False},
                    headers={"X-API-Key": read_key})
    assert r.status_code == 404, r.text

    other = client.post("/api/projects", json={"name": "Other report"}, headers=auth)
    assert other.status_code == 201, other.text
    other_key = client.post("/api/api-keys", json={
        "name": "other-agent", "project_id": other.json()["id"], "scopes": ["read", "write"],
    }, headers=auth).json()["plaintext"]
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": False},
                    headers={"X-API-Key": other_key})
    assert r.status_code == 404, r.text

    own = client.put("/api/projects/core/contributions", json={"repo": REPO,
                                                              "method": "own"},
                     headers=auth)
    assert own.status_code == 200, own.text
    key = _key(client, auth)
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": False},
                    headers={"X-API-Key": key})
    assert r.status_code == 422, r.text


def test_a_late_report_about_the_old_target_is_refused(client, auth):
    """PUT target A, change it to B, then a report about A is 422 and B stays unread."""
    other = "github.com/other/place"
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    changed = client.put("/api/projects/core/contributions",
                         json={**_fork_body(), "target_repo": other}, headers=auth)
    assert changed.status_code == 200, changed.text
    assert changed.json()["target_state"] == "unknown"
    assert changed.json()["target_checked_at"] is None
    key = _key(client, auth)
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": True},
                    headers={"X-API-Key": key})
    assert r.status_code == 422, r.text
    assert TARGET in r.text
    assert other in r.text
    read = client.get("/api/projects/core/contributions", params={"repo": REPO}, headers=auth)
    assert read.status_code == 200, read.text
    row = read.json()["contributions"][0]
    assert row["target_repo"] == other
    assert row["target_state"] == "unknown"
    assert row["target_checked_at"] is None


def test_a_report_about_the_stored_target_accepts_git_and_ssh_spellings(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    checked = "2027-01-01T12:00:00+00:00"
    for spelling in (TARGET + ".git", "git@github.com:upstream/project"):
        r = client.post("/api/projects/core/contributions/target-report",
                        json={"repo": REPO, "target_repo": spelling, "readable": True,
                              "checked_at": checked},
                        headers={"X-API-Key": key})
        assert r.status_code == 200, (spelling, r.text)
        assert r.json()["target_repo"] == TARGET
        assert r.json()["target_state"] == "readable"
        assert r.json()["target_checked_at"] == checked


def test_a_watcher_reports_a_pr_answer_and_branch_list(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    checked = "2027-01-01T12:00:00+00:00"
    report = {
        "repo": REPO, "target_repo": TARGET, "readable": True, "checked_at": checked,
        "can_open_pr": False,
        "branches": [
            {"name": "trunk", "merged_count": 2},
            {"name": "release", "merged_count": 9},
        ],
    }
    r = client.post("/api/projects/core/contributions/target-report", json=report,
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["target_can_open_pr"] is False
    assert saved["branches"] == [
        {"name": "release", "merged_count": 9}, {"name": "trunk", "merged_count": 2}]

    read = client.get("/api/projects/core/contributions", params={"repo": REPO}, headers=auth)
    assert read.status_code == 200, read.text
    row = read.json()["contributions"][0]
    assert row["target_can_open_pr"] is False
    assert row["branches"][0] == {"name": "release", "merged_count": 9}

    # An older watcher sending neither new part is accepted, and nulls the PR answer.
    older = client.post("/api/projects/core/contributions/target-report",
                        json={"repo": REPO, "target_repo": TARGET, "readable": True,
                              "checked_at": checked},
                        headers={"X-API-Key": key})
    assert older.status_code == 200, older.text
    assert older.json()["target_can_open_pr"] is None
    assert older.json()["branches"] == [
        {"name": "release", "merged_count": 9}, {"name": "trunk", "merged_count": 2}]


def test_changing_the_target_clears_the_pr_answer_and_branch_list(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    r = client.post("/api/projects/core/contributions/target-report",
                    json={"repo": REPO, "target_repo": TARGET, "readable": True,
                          "can_open_pr": True,
                          "branches": [{"name": "trunk", "merged_count": 4}]},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    assert r.json()["branches"] == [{"name": "trunk", "merged_count": 4}]
    other = "github.com/other/place"
    changed = client.put("/api/projects/core/contributions",
                         json={**_fork_body(), "target_repo": other}, headers=auth)
    assert changed.status_code == 200, changed.text
    assert changed.json()["target_can_open_pr"] is None
    assert changed.json()["branches"] == []


def test_a_target_report_refuses_a_malformed_branch_entry(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    bad = client.post("/api/projects/core/contributions/target-report",
                      json={"repo": REPO, "target_repo": TARGET, "readable": True,
                            "branches": [{"name": "trunk", "merged_count": -1}]},
                      headers={"X-API-Key": key})
    assert bad.status_code == 422, bad.text


def test_a_look_report_stores_and_returns_the_last_look(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    r = client.post("/api/projects/core/contributions/look-report",
                    json={"repo": REPO, "target_repo": TARGET, "target_branch": "trunk",
                          "looked_at": "2027-01-01T12:00:00+00:00", "failed": False,
                          "behind": 3007, "conflict": True, "conflict_count": 3,
                          "target_commit": "abc123"},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["last_look"]["behind"] == 3007
    assert saved["last_look"]["conflict"] is True
    assert saved["last_look"]["conflict_count"] == 3
    assert saved["last_look"]["target_commit"] == "abc123"
    read = client.get("/api/projects/core/contributions", params={"repo": REPO}, headers=auth)
    assert read.status_code == 200, read.text
    assert read.json()["contributions"][0]["last_look"]["behind"] == 3007

    failed = client.post("/api/projects/core/contributions/look-report",
                         json={"repo": REPO, "target_repo": TARGET,
                               "target_branch": "trunk",
                               "looked_at": "2027-01-01T12:30:00+00:00", "failed": True,
                               "reason": "target fetch failed"},
                         headers={"X-API-Key": key})
    assert failed.status_code == 200, failed.text
    look = failed.json()["last_look"]
    assert look["failed"] is True
    assert look["behind"] is None and look["conflict"] is None
    assert look["reason"] == "target fetch failed"


def test_a_look_report_forbids_extra_fields_and_free_text(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    extra = client.post("/api/projects/core/contributions/look-report",
                        json={"repo": REPO, "target_repo": TARGET,
                              "target_branch": "trunk", "failed": False, "behind": 1,
                              "conflict": False, "login": "person"},
                        headers={"X-API-Key": key})
    assert extra.status_code == 422, extra.text
    free = client.post("/api/projects/core/contributions/look-report",
                       json={"repo": REPO, "target_repo": TARGET,
                             "target_branch": "trunk", "failed": True,
                             "reason": "fatal: repository not found"},
                       headers={"X-API-Key": key})
    assert free.status_code == 422, free.text


def test_a_look_report_refuses_another_target_or_branch(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    key = _key(client, auth)
    wrong_target = client.post("/api/projects/core/contributions/look-report",
                               json={"repo": REPO, "target_repo": "github.com/other/place",
                                     "target_branch": "trunk", "failed": False,
                                     "behind": 1, "conflict": False},
                               headers={"X-API-Key": key})
    assert wrong_target.status_code == 422, wrong_target.text
    wrong_branch = client.post("/api/projects/core/contributions/look-report",
                               json={"repo": REPO, "target_repo": TARGET,
                                     "target_branch": "develop", "failed": False,
                                     "behind": 1, "conflict": False},
                               headers={"X-API-Key": key})
    assert wrong_branch.status_code == 422, wrong_branch.text
    read = client.get("/api/projects/core/contributions", params={"repo": REPO}, headers=auth)
    assert read.json()["contributions"][0]["last_look"] is None


def test_a_look_report_needs_write_reach_and_a_stored_target(client, auth):
    assert client.put("/api/projects/core/contributions", json=_fork_body(),
                      headers=auth).status_code == 200
    read_key = _key(client, auth, scopes=("read",))
    body = {"repo": REPO, "target_repo": TARGET, "target_branch": "trunk",
            "failed": False, "behind": 0, "conflict": False}
    denied = client.post("/api/projects/core/contributions/look-report", json=body,
                         headers={"X-API-Key": read_key})
    assert denied.status_code == 404, denied.text
    own = client.put("/api/projects/core/contributions",
                     json={"repo": REPO, "method": "own"}, headers=auth)
    assert own.status_code == 200, own.text
    key = _key(client, auth)
    refused = client.post("/api/projects/core/contributions/look-report", json=body,
                          headers={"X-API-Key": key})
    assert refused.status_code == 422, refused.text
