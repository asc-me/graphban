"""GRPH-3471: the details of an unfixed finding stay on the box; critical/high file fixes."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Item, Membership, Prd, Project, User
from app.services import box_push
from app.services import documents as docs
from app.services import spec_publish
from app.services import spec_reviews as svc

BODY = ("# Auth flow\n\n## Rules\n- only an admin can delete\n\n```mermaid\nflowchart TD\n"
        "  %% type: user-flow\n  A[Start] --> B[Done]\n```\n")
SECRET = "send header X-Forwarded-Admin: 1 to reach delete-all"


@pytest.fixture()
def pid():
    s = SessionLocal()
    try:
        return s.scalars(select(Project.id)).first()
    finally:
        s.close()


@pytest.fixture()
def spec(client, auth, pid):
    res = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow", "body": BODY})
    assert res.status_code == 200, res.text
    return "auth-flow"


def _url(slug):
    return f"/api/specs/{slug}/security-review"


def _record(client, auth, pid, severities=("critical", "high", "medium")):
    return client.post(_url("auth-flow"), headers=auth, json={
        "project_id": pid, "commit": "abc123", "sound": ["a"], "not_checked": ["b"],
        "findings": [{"severity": s, "summary": f"{s} finding", "details": SECRET}
                     for s in severities]})


def _fixes(pid):
    s = SessionLocal()
    try:
        return [(i.title, i.description, i.kind, i.line_id) for i in s.scalars(
            select(Item).where(Item.project_id == pid, Item.title.like("Security (%")))]
    finally:
        s.close()


@pytest.fixture()
def reader_headers(pid):
    from app.security.jwt import create_access_token
    s = SessionLocal()
    try:
        u = User(id="reader1", email="reader1@example.com", name="Reader", handle="reader1",
                 password_hash="x")
        s.add(u)
        s.add(Membership(user_id="reader1", project_id=pid, role="member", access="read"))
        s.commit()
        return {"Authorization": f"Bearer {create_access_token('reader1')}"}
    finally:
        s.close()


def test_details_are_absent_from_every_outgoing_surface(client, auth, pid, spec, reader_headers):
    assert _record(client, auth, pid).status_code == 200, "record failed"
    sec = client.get(_url(spec), headers=auth, params={"project_id": pid}).json()
    assert all("details" in f for f in sec["findings"])  # a writer sees them on the box
    created = client.post("/api/prds", headers=auth, json={
        "title": "Auth PRD", "project_id": pid, "template": "standard"})
    assert created.status_code == 201, created.text
    s = SessionLocal()
    try:
        # exported spec / what an agent reads
        exported = docs.get_document(s, pid, slug=spec)
        # published spec and console push
        prd = s.get(Prd, (pid, created.json()["id"]))
        project = s.get(Project, pid)
        published = spec_publish.spec_payload(s, prd, project)
        # console report
        report = box_push.build_box_push(s, with_counts=True)
    finally:
        s.close()
    assert SECRET not in json.dumps(exported)
    section = exported["security_review"]
    assert section["findings"] and all("details" not in f for f in section["findings"])
    assert all({"summary", "severity", "item_id"} <= set(f) for f in section["findings"])
    # spec_payload and the box-push console report do not carry the section yet
    assert SECRET not in json.dumps(published)
    assert SECRET not in json.dumps(report)
    # filed ticket
    assert _fixes(pid) and all(SECRET not in t + d for t, d, _, _ in _fixes(pid))
    # a person who can only read
    got = client.get(_url(spec), headers=reader_headers, params={"project_id": pid})
    assert got.status_code == 200 and SECRET not in got.text
    fid = sec["findings"][0]["id"]
    refused = client.get(f"{_url(spec)}/findings/{fid}/details", headers=reader_headers,
                         params={"project_id": pid})
    assert refused.status_code == 403 and SECRET not in refused.text
    ok = client.get(f"{_url(spec)}/findings/{fid}/details", headers=auth,
                    params={"project_id": pid})
    assert ok.json()["details"] == SECRET


def test_critical_and_high_file_a_fix_medium_waits_and_repeat_files_nothing(
        client, auth, pid, spec):
    assert _record(client, auth, pid).status_code == 200
    fixes = _fixes(pid)
    assert len(fixes) == 2 and all(k == "fix" and line for _, _, k, line in fixes)
    assert _record(client, auth, pid).status_code == 200
    assert len(_fixes(pid)) == 2
    sec = client.get(_url(spec), headers=auth, params={"project_id": pid}).json()
    medium = next(f for f in sec["findings"] if f["severity"] == "medium")
    assert medium["item_id"] is None
    filed = client.post(f"{_url(spec)}/findings/{medium['id']}/file", headers=auth,
                        params={"project_id": pid})
    assert filed.status_code == 200 and filed.json()["item_id"]
    assert len(_fixes(pid)) == 3
