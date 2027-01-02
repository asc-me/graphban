"""Recording a published release and reading which merged tasks are in it (GRPH-3489).

Sabotage: make `_contains` return True, or drop the unique (project, version) check in
`record_release`, or drop the write check in `routers/releases._check`; the matching test fails.
"""
from __future__ import annotations

import pytest

from app.models import Item, Release
from app.services import releases as releases_svc

from tests.test_arbiter_key import db, proj, other_proj  # noqa: F401 - fixtures

A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40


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


def _merged_at(db, iid, when):
    from datetime import datetime, timezone

    from app.services import flow_stages

    item = db.get(Item, iid)
    at = datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(timezone.utc)
    note = flow_stages.forge_note("1", flow_stages.FORGE_MERGED, at, C)
    item.evidence = [*item.evidence, {"kind": "note", "detail": note,
                                      "url": "https://github.com/o/r/pull/1"}]
    db.commit()


def test_a_task_merged_before_the_first_record_is_never_unreleased(client, auth, proj, db):
    old = _task(client, auth, proj, db, "old", commit=C)
    _merged_at(db, old, "2025-12-01T00:00:00Z")
    _post(client, auth, proj)  # first release published 2026-01-02
    rows = client.get(f"/api/projects/{proj}/release-tasks", headers=auth).json()["tasks"]
    assert rows[0]["state"] == "unknown"


def test_a_task_merged_after_the_newest_record_is_still_unreleased(client, auth, proj, db):
    new = _task(client, auth, proj, db, "new", commit=C)
    _merged_at(db, new, "2026-02-01T00:00:00Z")
    _post(client, auth, proj)
    rows = client.get(f"/api/projects/{proj}/release-tasks", headers=auth).json()["tasks"]
    assert rows[0]["state"] == "unreleased"


def test_recording_the_same_backfill_twice_keeps_the_rows_and_commits(client, auth, proj, db):
    """The same earlier-release record posted twice leaves one row and the same commits."""
    first = _post(client, auth, proj, version="2026.0.9", tag="v2026.0.9", commit=A,
                  published_at="2025-12-01T00:00:00Z", commits=[A])
    second = _post(client, auth, proj, version="2026.1.1")
    assert first.status_code == 201 and second.status_code == 201
    again_first = _post(client, auth, proj, version="2026.0.9", tag="v2026.0.9", commit=A,
                        published_at="2025-12-01T00:00:00Z", commits=[A])
    again_second = _post(client, auth, proj, version="2026.1.1")
    assert again_first.status_code == 200 and again_first.json()["created"] is False
    assert again_second.status_code == 200 and again_second.json()["created"] is False
    db.expire_all()
    rows = {r.version: r for r in db.query(Release).filter(Release.project_id == proj).all()}
    assert set(rows) == {"2026.0.9", "2026.1.1"}
    assert rows["2026.0.9"].commits == [A]
    assert rows["2026.1.1"].commits == [A, B]


def test_a_task_in_two_ranges_is_credited_to_the_release_published_first(client, auth, proj, db):
    t = _task(client, auth, proj, db, "both", commit=A)
    # recorded later (as a backfill is) but published first
    _post(client, auth, proj, version="2026.1.2", tag="t2", commit=C,
          published_at="2026-01-03T00:00:00Z", commits=[A, C])
    _post(client, auth, proj, version="2026.1.1", commits=[A, B])
    rows = {r["id"]: r for r in client.get(f"/api/projects/{proj}/release-tasks",
                                           headers=auth).json()["tasks"]}
    assert rows[t]["first_release"] == "2026.1.1"


def test_indexed_replies_keep_release_order_for_every_commit_shape(client, auth, proj, db):
    t_short = _task(client, auth, proj, db, "short", commit=A[:8])
    t_many = _task(client, auth, proj, db, "several", commit=B)
    t_full = _task(client, auth, proj, db, "full", commit=C)
    t_none = _task(client, auth, proj, db, "none", commit=D)
    assert _post(client, auth, proj, version="2026.1.1", tag="v1", commit=A,
                 published_at="2026-01-02T00:00:00Z", commits=[A]).status_code == 201
    assert _post(client, auth, proj, version="2026.1.2", tag="v2", commit=B,
                 published_at="2026-01-03T00:00:00Z", commits=[A, B]).status_code == 201
    assert _post(client, auth, proj, version="2026.1.3", tag="v3", commit=C,
                 published_at="2026-01-04T00:00:00Z", commits=[B, C]).status_code == 201
    rows = {r["id"]: r for r in client.get(f"/api/projects/{proj}/release-tasks",
                                           headers=auth).json()["tasks"]}
    assert rows[t_short]["releases"] == ["2026.1.1", "2026.1.2"]
    assert rows[t_short]["first_release"] == "2026.1.1"
    assert rows[t_many]["releases"] == ["2026.1.2", "2026.1.3"]
    assert rows[t_many]["first_release"] == "2026.1.2"
    assert rows[t_full]["releases"] == ["2026.1.3"]
    assert rows[t_full]["first_release"] == "2026.1.3"
    assert rows[t_none]["releases"] == [] and rows[t_none]["state"] == "unreleased"
    assert rows[t_none]["first_release"] is None
    one = client.get(f"/api/projects/{proj}/releases/2026.1.3", headers=auth).json()
    assert {t["id"]: t["first_in_this_release"] for t in one["tasks"]} == {
        t_many: False, t_full: True}
    assert [t["id"] for t in one["tasks"]] == sorted([t_many, t_full])


def test_lookups_count_commit_comparisons_not_tasks_times_releases(db, proj, monkeypatch):
    from datetime import datetime, timezone

    n_releases, per_release, n_tasks = 8, 5, 12
    releases = []
    for i in range(n_releases):
        base = f"{i + 1:07x}" + "0" * 33
        extra = [f"{100 + i * per_release + j:07x}" + "1" * 33
                 for j in range(per_release)]
        row = Release(project_id=proj, version=f"2026.{i + 1}.1", tag=f"v{i}",
                      commit=base, commits=[base, *extra],
                      published_at=datetime(2026, 1, i + 2, tzinfo=timezone.utc))
        db.add(row)
        releases.append(row)
    for i in range(n_tasks):
        if i < n_releases:
            sha = f"{i + 1:07x}" + "0" * 33
        elif i % 2:
            sha = f"{500 + i:07x}" + "2" * 33
        else:
            sha = f"{100 + (i % n_releases) * per_release:07x}" + "1" * 33
        db.add(Item(id=f"perf-{i}", project_id=proj, number=1000 + i,
                    title=f"perf {i}", status="done",
                    evidence=[{"kind": "url", "url": "https://github.com/o/r/pull/1",
                               "commit": sha, "detail": "merged by gbfleet: squash of x"}]))
    db.commit()

    calls = {"n": 0}
    real = releases_svc._matches

    def counted(c, sha):
        calls["n"] += 1
        return real(c, sha)

    monkeypatch.setattr(releases_svc, "_matches", counted)
    rows = releases_svc.task_releases(db, proj)
    assert len(rows) == n_tasks
    assert calls["n"] <= n_tasks
    assert calls["n"] < n_tasks * n_releases

    calls["n"] = 0
    one = releases_svc.release_tasks(db, db.get(Release, releases[0].id))
    assert calls["n"] <= n_tasks
    assert calls["n"] < n_tasks * n_releases
    assert {t["id"] for t in one["tasks"]} == {rows[0]["id"], rows[8]["id"]}
