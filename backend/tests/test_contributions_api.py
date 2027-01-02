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


# ---- Sending an approved preview and opening its target PR (GRPH-3567, P170) ----------------

def _ready_request(client, auth, *, title="Ready work", setting_body=None,
                   preview_target_branch="trunk"):
    """A prepared contribution request with one preview, ready for Send."""
    from app.db import SessionLocal
    from app.models import Project, utcnow
    from app.services import items as items_svc

    assert client.put("/api/projects/core/contributions",
                      json=setting_body or _fork_body(),
                      headers=auth).status_code == 200
    db = SessionLocal()
    try:
        project = db.get(Project, "core")
        project.repo_url = REPO
        db.commit()
        item = items_svc.create_item(
            db, title=title, description="GRPH-1 adds it.", project_id="core")
        item.status = "done"
        item.done_at = utcnow()
        db.commit()
        key = item.key
    finally:
        db.close()
    created = client.post(
        "/api/projects/core/contributions/requests",
        json={"repo": REPO, "items": [key]}, headers=auth)
    assert created.status_code == 200, created.text
    request_id = created.json()["id"]
    preview = client.post(
        f"/api/projects/core/contributions/requests/{request_id}/preview",
        json={
            "repo": REPO, "branch": "gbfleet/contribute/" + request_id,
            "commit": "e" * 40, "target_commit": "c" * 40,
            "target_branch": preview_target_branch,
            "files": [{"path": "work.py", "additions": 2, "deletions": 0}],
            "size": 2, "title": title, "description": "Adds it in plain words.",
            "file_versions": {"work.py": "a" * 40},
        },
        headers=auth,
    )
    assert preview.status_code == 200, preview.text
    return request_id


def _preview_of(client, auth, request_id):
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth)
    assert listed.status_code == 200, listed.text
    return next(row["preview"] for row in listed.json()["requests"]
                if row["id"] == request_id)


def test_an_api_key_that_tries_to_send_a_contribution_is_refused(client, auth):
    """Acceptance: an agent or API key that tries to approve is refused."""
    request_id = _ready_request(client, auth)
    preview = _preview_of(client, auth, request_id)
    key = _key(client, auth)
    for headers in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = client.post(
            f"/api/projects/core/contributions/requests/{request_id}/send",
            json={"repo": REPO, "commit": "e" * 40,
                  "preview_id": preview["preview_id"]}, headers=headers)
        assert r.status_code == 403, (headers, r.text)
        assert r.json()["rule_id"] == "project.contribution_send_person_only"
        assert "signed-in project writer presses Send" in r.json()["detail"]
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["approval"] is None
    assert listed[0]["approved"] is False

    sent = client.post(
        f"/api/projects/core/contributions/requests/{request_id}/send",
        json={"repo": REPO, "commit": "e" * 40,
              "preview_id": preview["preview_id"]}, headers=auth)
    assert sent.status_code == 200, sent.text
    saved = sent.json()
    assert saved["approved"] is True
    assert saved["preview"]["target_branch"] == "trunk"
    assert saved["approval"]["branch"] == "gbfleet/contribute/" + request_id
    assert saved["approval"]["commit"] == "e" * 40
    assert saved["approval"]["target_commit"] == "c" * 40
    assert saved["approval"]["title"] == "Ready work"
    assert saved["approval"]["description"] == "Adds it in plain words."
    assert saved["approval"]["target_repo"] == TARGET
    assert saved["approval"]["target_branch"] == "trunk"
    assert saved["approval"]["preview_id"] == preview["preview_id"]
    assert saved["approval"]["by"]


def test_send_must_name_the_commit_the_person_saw_or_it_is_a_conflict(client, auth):
    """Fault 2: Send approves what the person saw, not what the server holds now."""
    request_id = _ready_request(client, auth)
    preview = _preview_of(client, auth, request_id)
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    missing = client.post(send_path, json={"repo": REPO}, headers=auth)
    assert missing.status_code == 422, missing.text
    stale = client.post(send_path, json={"repo": REPO, "commit": "d" * 40,
                                         "preview_id": preview["preview_id"]}, headers=auth)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == "the preview changed; check it again"
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["approved"] is False
    assert listed[0]["approval"] is None

    good = client.post(send_path, json={"repo": REPO, "commit": "e" * 40,
                                        "preview_id": preview["preview_id"]}, headers=auth)
    assert good.status_code == 200, good.text
    assert good.json()["approved"] is True


def test_unseen_files_bound_to_the_prepared_commit_cannot_be_sent(client, auth):
    """Fault 1: a file added by a new preview after Send is not approved until Send again."""
    request_id = _ready_request(client, auth)
    old_preview = _preview_of(client, auth, request_id)
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    preview_path = f"/api/projects/core/contributions/requests/{request_id}/preview"
    opened_path = f"/api/projects/core/contributions/requests/{request_id}/opened"
    body = {"repo": REPO, "pr_number": 12, "preview_id": old_preview["preview_id"],
            "pr_url": "https://github.com/upstream/project/pull/12"}
    sent = client.post(send_path, json={"repo": REPO, "commit": "e" * 40,
                                        "preview_id": old_preview["preview_id"]},
                       headers=auth)
    assert sent.status_code == 200, sent.text

    reprepared = client.post(preview_path, json={
        "repo": REPO, "branch": "gbfleet/contribute/" + request_id,
        "commit": "f" * 40, "target_commit": "c" * 40,
        "files": [
            {"path": "work.py", "additions": 2, "deletions": 0},
            {"path": "secret.env", "additions": 1, "deletions": 0},
        ],
        "size": 3, "title": "Ready work", "description": "Adds it in plain words.",
        "file_versions": {"work.py": "a" * 40, "secret.env": "s" * 40},
    }, headers=auth)
    assert reprepared.status_code == 200, reprepared.text
    assert reprepared.json()["preview"]["commit"] == "f" * 40
    assert reprepared.json()["approved"] is False
    new_preview = reprepared.json()["preview"]

    refused = client.post(opened_path, json=body, headers=auth)
    assert refused.status_code == 422, refused.text
    # Sending is bound to the commit that was displayed, so the old commit is stale.
    stale = client.post(send_path, json={"repo": REPO, "commit": "e" * 40,
                                         "preview_id": old_preview["preview_id"]},
                        headers=auth)
    assert stale.status_code == 409, stale.text
    resent = client.post(send_path, json={"repo": REPO, "commit": "f" * 40,
                                          "preview_id": new_preview["preview_id"]},
                         headers=auth)
    assert resent.status_code == 200, resent.text
    assert resent.json()["approval"]["commit"] == "f" * 40
    assert client.post(opened_path, json={**body, "preview_id": new_preview["preview_id"]},
                       headers=auth).status_code == 200


def test_opening_needs_a_person_send_and_marks_the_pr_in_the_same_transaction(client, auth):
    request_id = _ready_request(client, auth)
    preview_id = _preview_of(client, auth, request_id)["preview_id"]
    key = _key(client, auth)
    path = f"/api/projects/core/contributions/requests/{request_id}/opened"
    body = {"repo": REPO, "pr_number": 42, "preview_id": preview_id,
            "pr_url": "https://github.com/upstream/project/pull/42"}
    # An API key reporting an opened PR without a person's Send is refused.
    refused = client.post(path, json=body, headers={"X-API-Key": key})
    assert refused.status_code == 422, refused.text
    assert "Send" in refused.text
    assert client.get("/api/projects/core/contributions/sent-files",
                      params={"repo": REPO}, headers=auth).json()["files"] == {}

    assert client.post(
        f"/api/projects/core/contributions/requests/{request_id}/send",
        json={"repo": REPO, "commit": "e" * 40, "preview_id": preview_id},
        headers=auth).status_code == 200
    missing_id = client.post(path, json={"repo": REPO, "pr_number": 42, "pr_url": body["pr_url"]},
                             headers={"X-API-Key": key})
    assert missing_id.status_code == 422
    opened = client.post(path, json=body, headers={"X-API-Key": key})
    assert opened.status_code == 200, opened.text
    saved = opened.json()
    assert saved["status"] == "opened"
    assert saved["pr_number"] == 42
    assert saved["pr_url"] == body["pr_url"]
    assert saved["opened_at"]
    assert saved["opening_problem"] == ""
    assert client.get("/api/projects/core/contributions/sent-files",
                      params={"repo": REPO}, headers=auth).json()["files"] == {
        "work.py": ["a" * 40]}

    # The same Send reported twice keeps the first PR and does not replace versions.
    again = client.post(path, json={**body, "pr_number": 99,
                                    "pr_url": "https://github.com/upstream/project/pull/99"},
                        headers={"X-API-Key": key})
    assert again.status_code == 200, again.text
    assert again.json()["pr_number"] == 42
    assert again.json()["pr_url"] == body["pr_url"]
    assert client.get("/api/projects/core/contributions/sent-files",
                      params={"repo": REPO}, headers=auth).json()["files"] == {
        "work.py": ["a" * 40]}


@pytest.mark.parametrize("field,value,new_commit", [
    ("branch", "gbfleet/contribute/other", None),
    ("commit", "f" * 40, "f" * 40),
    ("target_commit", "d" * 40, None),
    ("title", "A different title", None),
    ("description", "A different description.", None),
    ("size", 99, None),
    ("dependencies", [{"id": "GRPH-999", "title": "hidden dep"}], None),
])
def test_a_preview_changed_after_send_is_not_opened_until_sent_again(
        client, auth, field, value, new_commit):
    request_id = _ready_request(client, auth)
    old_preview = _preview_of(client, auth, request_id)
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    preview_path = f"/api/projects/core/contributions/requests/{request_id}/preview"
    opened_path = f"/api/projects/core/contributions/requests/{request_id}/opened"
    body = {"repo": REPO, "pr_number": 7, "preview_id": old_preview["preview_id"],
            "pr_url": "https://github.com/upstream/project/pull/7"}
    assert client.post(send_path, json={"repo": REPO, "commit": "e" * 40,
                                        "preview_id": old_preview["preview_id"]},
                       headers=auth).status_code == 200

    changed = {
        "repo": REPO, "branch": "gbfleet/contribute/" + request_id,
        "commit": new_commit or "e" * 40, "target_commit": "c" * 40,
        "target_branch": "trunk",
        "files": [{"path": "work.py", "additions": 2, "deletions": 0}],
        "size": 2, "title": "Ready work", "description": "Adds it in plain words.",
        "file_versions": {"work.py": "b" * 40 if field == "commit" else "a" * 40},
    }
    changed[field] = value
    preview = client.post(preview_path, json=changed, headers=auth)
    assert preview.status_code == 200, preview.text
    current = preview.json()["preview"]
    if field == "dependencies":
        assert preview.json()["dependencies"] == value
    else:
        assert current[field] == value

    refused = client.post(opened_path, json=body, headers=auth)
    assert refused.status_code == 422, refused.text
    assert "Send" in refused.text
    assert preview.json()["approved"] is False

    stale = client.post(send_path, json={
        "repo": REPO, "commit": old_preview["commit"],
        "preview_id": old_preview["preview_id"],
    }, headers=auth)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == "the preview changed; check it again"

    if field == "title":
        # Restoring the original content must not revive the first Send.
        restored = client.post(preview_path, json={**changed, "title": old_preview["title"]},
                               headers=auth)
        assert restored.status_code == 200, restored.text
        assert restored.json()["preview"]["preview_id"] == old_preview["preview_id"]
        delayed = client.post(opened_path, json=body, headers=auth)
        assert delayed.status_code == 422, delayed.text
        assert restored.json()["approved"] is False
        assert restored.json()["approval"] is None
        assert client.post(preview_path, json=changed, headers=auth).status_code == 200

    # A new press on the changed preview opens it.
    resent = client.post(send_path, json={"repo": REPO, "commit": current["commit"],
                                          "preview_id": current["preview_id"]}, headers=auth)
    assert resent.status_code == 200, resent.text
    identical = client.post(preview_path, json=changed, headers=auth)
    assert identical.status_code == 200, identical.text
    assert identical.json()["approved"] is True
    assert identical.json()["approval"] == resent.json()["approval"]
    # The first watcher finished after the second Send. Its PR cannot mark B's files sent.
    delayed = client.post(opened_path, json=body, headers=auth)
    assert delayed.status_code == 422, delayed.text
    assert "preview" in delayed.json()["detail"]
    assert client.get("/api/projects/core/contributions/sent-files",
                      params={"repo": REPO}, headers=auth).json()["files"] == {}
    report = {**body, "preview_id": current["preview_id"], "pr_number": 8,
              "pr_url": "https://github.com/upstream/project/pull/8"}
    opened = client.post(opened_path, json=report, headers=auth)
    assert opened.status_code == 200, opened.text
    assert opened.json()["status"] == "opened"
    assert opened.json()["pr_number"] == 8
    assert client.post(opened_path, json=body, headers=auth).status_code == 422
    replay = client.post(opened_path, json=report, headers=auth)
    assert replay.status_code == 200, replay.text
    assert replay.json()["opened_at"] == opened.json()["opened_at"]
    assert client.get("/api/projects/core/contributions/sent-files",
                      params={"repo": REPO}, headers=auth).json()["files"] == {
        "work.py": [changed["file_versions"]["work.py"]]}


TARGET_CHANGED = "the target changed after this preview was made; prepare it again"


@pytest.mark.parametrize("change,new_value", [
    ("target_repo", "github.com/stranger/other"),
    ("target_branch", "release"),
])
def test_changing_the_target_before_send_refuses_send_with_the_plain_409(
        client, auth, change, new_value):
    """Fault D: a target changed after the preview was made cannot be approved unseen."""
    request_id = _ready_request(client, auth)
    old_preview = _preview_of(client, auth, request_id)
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    preview_path = f"/api/projects/core/contributions/requests/{request_id}/preview"
    changed_body = {**_fork_body(), change: new_value}
    changed = client.put("/api/projects/core/contributions",
                         json=changed_body, headers=auth)
    assert changed.status_code == 200, changed.text
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["approved"] is False
    assert listed[0]["target_problem"] == TARGET_CHANGED
    refused = client.post(send_path, json={
        "repo": REPO, "commit": "e" * 40,
        "preview_id": old_preview["preview_id"],
    }, headers=auth)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == TARGET_CHANGED
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["approved"] is False
    assert listed[0]["approval"] is None

    # Preparing the preview again against the new target changes its id and can be sent.
    reprepared = client.post(preview_path, json={
        "repo": REPO, "branch": "gbfleet/contribute/" + request_id,
        "commit": "e" * 40, "target_commit": "c" * 40,
        "target_repo": changed_body["target_repo"],
        "target_branch": changed_body["target_branch"],
        "files": old_preview["files"], "size": old_preview["size"],
        "title": old_preview["title"], "description": old_preview["description"],
        "file_versions": {"work.py": "a" * 40},
    }, headers=auth)
    assert reprepared.status_code == 200, reprepared.text
    new_preview = reprepared.json()["preview"]
    assert new_preview["preview_id"] != old_preview["preview_id"]
    assert new_preview["target_repo"] == changed_body["target_repo"]
    assert new_preview["target_branch"] == changed_body["target_branch"]
    assert reprepared.json()["target_problem"] == ""
    sent = client.post(send_path, json={
        "repo": REPO, "commit": "e" * 40,
        "preview_id": new_preview["preview_id"],
    }, headers=auth)
    assert sent.status_code == 200, sent.text
    assert sent.json()["approved"] is True
    assert sent.json()["approval"]["target_repo"] == changed_body["target_repo"]
    assert sent.json()["approval"]["target_branch"] == changed_body["target_branch"]


@pytest.mark.parametrize("change,new_value", [
    ("target_repo", "github.com/stranger/other"),
    ("target_branch", "release"),
])
def test_changing_the_target_after_send_keeps_approved_false_and_shows_the_plain_text(
        client, auth, change, new_value):
    """Fault D: a changed target after Send invalidates approval and shows why on the page."""
    request_id = _ready_request(client, auth)
    old_preview = _preview_of(client, auth, request_id)
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    preview_path = f"/api/projects/core/contributions/requests/{request_id}/preview"
    opened_path = f"/api/projects/core/contributions/requests/{request_id}/opened"
    old_body = {"repo": REPO, "pr_number": 8, "preview_id": old_preview["preview_id"],
                "pr_url": "https://github.com/upstream/project/pull/8"}
    assert client.post(send_path, json={
        "repo": REPO, "commit": "e" * 40,
        "preview_id": old_preview["preview_id"],
    }, headers=auth).status_code == 200
    changed_body = {**_fork_body(), change: new_value}
    changed = client.put("/api/projects/core/contributions",
                         json=changed_body, headers=auth)
    assert changed.status_code == 200, changed.text
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["approved"] is False
    assert listed[0]["target_problem"] == TARGET_CHANGED
    # The old approval still names the target stored with the preview, not the setting's.
    assert listed[0]["approval"]["target_repo"] == TARGET
    assert listed[0]["approval"]["target_branch"] == "trunk"
    refused = client.post(opened_path, json=old_body, headers=auth)
    assert refused.status_code == 422, refused.text

    reprepared = client.post(preview_path, json={
        "repo": REPO, "branch": "gbfleet/contribute/" + request_id,
        "commit": "e" * 40, "target_commit": "c" * 40,
        "target_repo": changed_body["target_repo"],
        "target_branch": changed_body["target_branch"],
        "files": old_preview["files"], "size": old_preview["size"],
        "title": old_preview["title"], "description": old_preview["description"],
        "file_versions": {"work.py": "a" * 40},
    }, headers=auth)
    assert reprepared.status_code == 200, reprepared.text
    new_preview = reprepared.json()["preview"]
    assert new_preview["preview_id"] != old_preview["preview_id"]
    resent = client.post(send_path, json={
        "repo": REPO, "commit": "e" * 40,
        "preview_id": new_preview["preview_id"],
    }, headers=auth)
    assert resent.status_code == 200, resent.text
    assert resent.json()["approved"] is True
    assert resent.json()["approval"]["target_repo"] == changed_body["target_repo"]
    assert resent.json()["approval"]["target_branch"] == changed_body["target_branch"]
    link = (
        "https://github.com/upstream/project/pull/8"
        if changed_body["target_repo"] == TARGET
        else "https://github.com/stranger/other/pull/8"
    )
    opened = client.post(opened_path, json={
        "repo": REPO, "pr_number": 8, "pr_url": link, "preview_id": new_preview["preview_id"],
    }, headers=auth)
    assert opened.status_code == 200, opened.text


def test_preview_id_changes_when_only_the_preview_target_repository_changes(client, auth):
    """Fault D: target_repo is part of the preview id hash."""
    request_id = _ready_request(client, auth)
    old_preview = _preview_of(client, auth, request_id)
    preview_path = f"/api/projects/core/contributions/requests/{request_id}/preview"
    reprepared = client.post(preview_path, json={
        "repo": REPO, "branch": "gbfleet/contribute/" + request_id,
        "commit": "e" * 40, "target_commit": "c" * 40,
        "target_repo": "github.com/stranger/other",
        "target_branch": "trunk",
        "files": old_preview["files"], "size": old_preview["size"],
        "title": old_preview["title"], "description": old_preview["description"],
        "file_versions": {"work.py": "a" * 40},
    }, headers=auth)
    assert reprepared.status_code == 200, reprepared.text
    new_preview = reprepared.json()["preview"]
    assert new_preview["preview_id"] != old_preview["preview_id"]
    assert new_preview["target_repo"] == "github.com/stranger/other"
    assert reprepared.json()["target_repo"] == "github.com/stranger/other"


@pytest.mark.parametrize("pr_url,pr_number", [
    ("https://evil.example/pull/5", 5),
    ("http://github.com/upstream/project/pull/5", 5),
    ("https://github.com/someone/else/pull/5", 5),
    ("https://github.com/upstream/project/pull/6", 5),
    ("https://github.com/upstream/project/pull/5/files", 5),
])
def test_opened_link_must_be_the_targets_own_pull_request_url(
        client, auth, pr_url, pr_number):
    """Fault 7: /opened accepts only https://github.com/<target owner>/<name>/pull/<n>."""
    request_id = _ready_request(client, auth)
    preview_id = _preview_of(client, auth, request_id)["preview_id"]
    assert client.post(
        f"/api/projects/core/contributions/requests/{request_id}/send",
        json={"repo": REPO, "commit": "e" * 40, "preview_id": preview_id},
        headers=auth).status_code == 200
    refused = client.post(
        f"/api/projects/core/contributions/requests/{request_id}/opened",
        json={"repo": REPO, "preview_id": preview_id, "pr_number": pr_number, "pr_url": pr_url},
        headers=auth)
    assert refused.status_code == 422, refused.text
    assert "https://github.com/upstream/project/pull/" in refused.text


def test_an_opening_problem_stays_prepared_keeps_the_send_and_clears_on_success(
        client, auth):
    """Fault 6: a missing branch, refused push or refused PR is visible on the page."""
    request_id = _ready_request(client, auth)
    preview_id = _preview_of(client, auth, request_id)["preview_id"]
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    problem_path = f"/api/projects/core/contributions/requests/{request_id}/opening-problem"
    preview_path = f"/api/projects/core/contributions/requests/{request_id}/preview"
    opened_path = f"/api/projects/core/contributions/requests/{request_id}/opened"
    assert client.post(send_path, json={"repo": REPO, "commit": "e" * 40,
                                        "preview_id": preview_id},
                       headers=auth).status_code == 200

    problem = client.post(problem_path, json={
        "repo": REPO, "problem": "the prepared branch could not be pushed: refused",
    }, headers=auth)
    assert problem.status_code == 200, problem.text
    saved = problem.json()
    assert saved["status"] == "prepared"
    assert saved["approved"] is True
    assert saved["approval"]["commit"] == "e" * 40
    assert saved["opening_problem"] == "the prepared branch could not be pushed: refused"
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["opening_problem"] == saved["opening_problem"]

    opened = client.post(opened_path, json={
        "repo": REPO, "pr_number": 21, "preview_id": preview_id,
        "pr_url": "https://github.com/upstream/project/pull/21",
    }, headers=auth)
    assert opened.status_code == 200, opened.text
    assert opened.json()["status"] == "opened"
    assert opened.json()["opening_problem"] == ""

    other = _ready_request(client, auth, title="Another work")
    other_preview_id = _preview_of(client, auth, other)["preview_id"]
    other_send = f"/api/projects/core/contributions/requests/{other}/send"
    other_problem = f"/api/projects/core/contributions/requests/{other}/opening-problem"
    other_preview = f"/api/projects/core/contributions/requests/{other}/preview"
    assert client.post(other_send, json={"repo": REPO, "commit": "e" * 40,
                                         "preview_id": other_preview_id},
                       headers=auth).status_code == 200
    assert client.post(other_problem, json={"repo": REPO, "problem": "missing branch"},
                       headers=auth).status_code == 200
    cleared = client.post(other_preview, json={
        "repo": REPO, "branch": "gbfleet/contribute/" + other,
        "commit": "f" * 40, "target_commit": "c" * 40,
        "target_branch": "trunk",
        "files": [{"path": "work.py", "additions": 2, "deletions": 0}],
        "size": 2, "title": "Another work", "description": "Adds it in plain words.",
        "file_versions": {"work.py": "a" * 40},
    }, headers=auth)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["opening_problem"] == ""
    assert cleared.json()["approved"] is False


def test_send_refuses_422_when_the_repository_has_no_sending_setting(client, auth):
    """Fault B: Send is refused with a plain 422 when the setting does not send."""
    from app.db import SessionLocal
    from app.models import RepoContribution

    request_id = _ready_request(client, auth)
    preview_id = _preview_of(client, auth, request_id)["preview_id"]
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    changed = client.put("/api/projects/core/contributions",
                         json={"repo": REPO, "method": "own"}, headers=auth)
    assert changed.status_code == 200, changed.text
    refused = client.post(send_path, json={
        "repo": REPO, "commit": "e" * 40, "preview_id": preview_id,
    }, headers=auth)
    assert refused.status_code == 422, refused.text
    assert "does not send work to a target" in refused.json()["detail"]

    other = _ready_request(client, auth, title="No setting work")
    other_preview_id = _preview_of(client, auth, other)["preview_id"]
    db = SessionLocal()
    try:
        row = db.query(RepoContribution).filter(
            RepoContribution.project_id == "core", RepoContribution.repo == REPO
        ).one()
        db.delete(row)
        db.commit()
    finally:
        db.close()
    other_send = f"/api/projects/core/contributions/requests/{other}/send"
    missing = client.post(other_send, json={
        "repo": REPO, "commit": "e" * 40, "preview_id": other_preview_id,
    }, headers=auth)
    assert missing.status_code == 422, missing.text
    assert "does not send work to a target" in missing.json()["detail"]


def test_blank_target_branch_uses_the_previews_resolved_branch_through_send_and_open(
        client, auth):
    """Fault A: a blank setting sends against the branch the preview really used."""
    request_id = _ready_request(
        client, auth,
        setting_body={**_fork_body(), "target_branch": None},
        preview_target_branch="main",
    )
    preview = _preview_of(client, auth, request_id)
    assert preview["target_branch"] == "main"
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["target_branch"] == "main"
    assert listed[0]["preview"]["target_branch"] == "main"
    sent = client.post(
        f"/api/projects/core/contributions/requests/{request_id}/send",
        json={"repo": REPO, "commit": "e" * 40,
              "preview_id": preview["preview_id"]},
        headers=auth,
    )
    assert sent.status_code == 200, sent.text
    assert sent.json()["approved"] is True
    assert sent.json()["approval"]["target_branch"] == "main"
    opened = client.post(
        f"/api/projects/core/contributions/requests/{request_id}/opened",
        json={"repo": REPO, "pr_number": 31, "preview_id": preview["preview_id"],
              "pr_url": "https://github.com/upstream/project/pull/31"},
        headers=auth,
    )
    assert opened.status_code == 200, opened.text
    assert opened.json()["status"] == "opened"


def test_send_binds_to_the_whole_preview_id_not_only_the_commit(client, auth):
    """Fault C: unseen title, description or files under the same commit are not sent."""
    request_id = _ready_request(client, auth)
    old_preview = _preview_of(client, auth, request_id)
    send_path = f"/api/projects/core/contributions/requests/{request_id}/send"
    preview_path = f"/api/projects/core/contributions/requests/{request_id}/preview"
    reprepared = client.post(preview_path, json={
        "repo": REPO, "branch": "gbfleet/contribute/" + request_id,
        "commit": "e" * 40, "target_commit": "c" * 40,
        "target_branch": "trunk",
        "files": [
            {"path": "work.py", "additions": 2, "deletions": 0},
            {"path": "secret.env", "additions": 1, "deletions": 0},
        ],
        "size": 3, "title": "Unseen title",
        "description": "Unseen description.",
        "file_versions": {"work.py": "a" * 40, "secret.env": "s" * 40},
    }, headers=auth)
    assert reprepared.status_code == 200, reprepared.text
    new_preview = reprepared.json()["preview"]
    assert new_preview["commit"] == old_preview["commit"] == "e" * 40
    assert new_preview["preview_id"] != old_preview["preview_id"]
    assert reprepared.json()["approved"] is False

    stale = client.post(send_path, json={
        "repo": REPO, "commit": "e" * 40,
        "preview_id": old_preview["preview_id"],
    }, headers=auth)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == "the preview changed; check it again"
    listed = client.get("/api/projects/core/contributions/requests",
                        params={"status": "prepared"}, headers=auth).json()["requests"]
    assert listed[0]["approved"] is False

    good = client.post(send_path, json={
        "repo": REPO, "commit": "e" * 40,
        "preview_id": new_preview["preview_id"],
    }, headers=auth)
    assert good.status_code == 200, good.text
    assert good.json()["approved"] is True
    assert good.json()["approval"]["title"] == "Unseen title"
    assert good.json()["approval"]["description"] == "Unseen description."
    assert good.json()["approval"]["preview_id"] == new_preview["preview_id"]
