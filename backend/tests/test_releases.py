"""Recording a published release and reading which merged tasks are in it (GRPH-3489).

Sabotage: make `_contains` return True, or drop the unique (project, version) check in
`record_release`, or drop the write check in `routers/releases._check`; the matching test fails.
"""
from __future__ import annotations

import pytest

from app.models import Item, Release
from app.services import releases as releases_svc

from tests.test_arbiter_key import db, proj, other_proj  # noqa: F401 - fixtures

A, B, C = "a" * 40, "b" * 40, "c" * 40


def _task(client, auth, proj, db, title, commit=None, forge=False):
    r = client.post("/api/items", json={"title": title, "project_id": proj}, headers=auth)
    assert r.status_code in (200, 201), r.text
    iid = r.json()["id"]
    item = db.query(Item).filter(Item.project_id == proj, Item.title == title).one()
    ev = []
    if commit:
        ev.append({"kind": "url", "url": "https://github.com/o/r/pull/1", "commit": commit,
                   "detail": "merged by gbfleet: squash of x"})
    if forge:
        ev.append({"kind": "note", "url": "https://github.com/o/r/pull/2",
                   "detail": "forge: pull request #2 merged on GitHub at 2026-01-01T00:00:00Z"})
    item.status = "done"
    item.evidence = ev
    db.commit()
    return iid


def _post(client, auth, proj, **kw):
    body = {"version": "2026.1.1", "tag": "v2026.1.1", "commit": B,
            "published_at": "2026-01-02T00:00:00Z", "commits": [A, B]}
    body.update(kw)
    return client.post(f"/api/projects/{proj}/releases", json=body, headers=auth)


def test_records_and_repeating_does_not_make_a_second(client, auth, proj, db):
    r = _post(client, auth, proj)
    assert r.status_code == 201 and r.json()["created"] is True
    r2 = _post(client, auth, proj, commits=[A, B, C])
    assert r2.status_code == 200 and r2.json()["created"] is False
    db.expire_all()
    [row] = db.query(Release).all()
    assert row.commits == [A, B, C]
    assert r2.json()["commit_count"] == 3


def test_tasks_released_unreleased_and_unknown(client, auth, proj, db):
    t_a = _task(client, auth, proj, db, "in first", commit=A)
    t_c = _task(client, auth, proj, db, "later", commit=C)
    t_u = _task(client, auth, proj, db, "merged elsewhere", forge=True)
    assert _post(client, auth, proj).status_code == 201
    assert _post(client, auth, proj, version="2026.1.2", tag="v2026.1.2", commit=C,
                 published_at="2026-01-03T00:00:00Z", commits=[A, C]).status_code == 201
    rows = {t["id"]: t for t in client.get(f"/api/projects/{proj}/release-tasks",
                                           headers=auth).json()["tasks"]}
    assert rows[t_a]["first_release"] == "2026.1.1"
    assert rows[t_a]["releases"] == ["2026.1.1", "2026.1.2"]
    assert rows[t_c]["first_release"] == "2026.1.2"
    assert rows[t_u]["state"] == "unknown" and rows[t_u]["first_release"] is None
    one = client.get(f"/api/projects/{proj}/releases/2026.1.2", headers=auth).json()
    assert {t["id"]: t["first_in_this_release"] for t in one["tasks"]} == {t_a: False, t_c: True}
    assert [t["id"] for t in one["unknown"]] == [t_u]


def test_a_task_in_no_release_is_unreleased(client, auth, proj, db):
    t = _task(client, auth, proj, db, "alone", commit=C)
    _post(client, auth, proj)
    rows = client.get(f"/api/projects/{proj}/release-tasks", headers=auth).json()["tasks"]
    assert rows[0]["id"] == t and rows[0]["state"] == "unreleased"


def test_short_commit_ids_match_by_prefix_but_tiny_ones_do_not(db):
    row = Release(project_id="p", version="1", tag="t", commit=B, published_at=None,
                  commits=[A])
    assert releases_svc._contains(row, A[:8])
    assert not releases_svc._contains(row, A[:3])
    assert not releases_svc._contains(row, C)


def test_only_a_writer_can_record(client, auth, proj, other_proj, db):
    ro = client.post("/api/api-keys", json={"name": "ro", "project_id": proj,
                                            "scopes": ["read"]}, headers=auth).json()["plaintext"]
    rw = client.post("/api/api-keys", json={"name": "rw", "project_id": proj,
                                            "scopes": ["read", "write"]},
                     headers=auth).json()["plaintext"]
    body = {"version": "9", "tag": "v9", "commit": A, "published_at": "2026-01-02T00:00:00Z"}
    assert client.post(f"/api/projects/{proj}/releases", json=body,
                       headers={"X-API-Key": ro}).status_code == 403
    assert client.post(f"/api/projects/{other_proj}/releases", json=body,
                       headers={"X-API-Key": rw}).status_code == 404
    assert client.post(f"/api/projects/{proj}/releases", json=body).status_code == 401
    r = client.post(f"/api/projects/{proj}/releases", json=body, headers={"X-API-Key": rw})
    assert r.status_code == 201
    assert db.query(Release).count() == 1


def test_missing_fields_are_refused(client, auth, proj):
    assert _post(client, auth, proj, commit="  ").status_code == 422
    assert client.get(f"/api/projects/{proj}/releases/nope", headers=auth).status_code == 404
