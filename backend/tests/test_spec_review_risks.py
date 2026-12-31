"""GRPH-3472: the Security review section's remainder — what was reviewed, untrue
statements, finding state, and risk acceptance by an owner or admin only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Document, Membership, Project, User
from app.services import documents as docs
from app.services import spec_reviews as reviews

BODY = "# Auth flow\n\n## Rules\n- only an admin can delete\n\n## Sessions\n- cookies HttpOnly\n"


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


def _record(client, auth, pid, slug="auth-flow", severity="high"):
    return client.post(_url(slug), headers=auth, json={
        "project_id": pid, "commit": "abc123", "sound": ["cookies"], "not_checked": ["rates"],
        "model": "opus", "independent": True,
        "not_true": [{"statement": "only an admin can delete", "item_id": "GRPH-1"}],
        "decisions": ["Is SSO in scope?"],
        "findings": [{"severity": severity, "summary": "delete is open to members",
                      "spec_part": "Rules", "confirmation": "test",
                      "recommendation": "check the role"}]})


def _finding_id(client, auth, pid, slug="auth-flow"):
    return client.get(_url(slug), headers=auth, params={"project_id": pid}).json()["findings"][0]["id"]


def _member(pid, uid, role, access="write"):
    from app.security.jwt import create_access_token
    s = SessionLocal()
    try:
        s.add(User(id=uid, email=f"{uid}@example.com", name=uid, handle=uid, password_hash="x"))
        s.add(Membership(user_id=uid, project_id=pid, role=role, access=access))
        s.commit()
    finally:
        s.close()
    return {"Authorization": f"Bearer {create_access_token(uid)}"}


def _state(client, headers, pid, fid, **body):
    return client.post(f"{_url('auth-flow')}/findings/{fid}/state", headers=headers,
                       json={"project_id": pid, **body})


def test_review_on_locked_version_changes_nothing_and_shows_everywhere(client, auth, pid, spec):
    s = SessionLocal()
    try:
        before = [(d.version, d.content_hash, docs.body_text(d)) for d in docs._spec_rows(s, pid, spec)]
    finally:
        s.close()
    assert _record(client, auth, pid).status_code == 200
    s = SessionLocal()
    try:
        after = [(d.version, d.content_hash, docs.body_text(d)) for d in docs._spec_rows(s, pid, spec)]
        exported = docs.get_document(s, pid, slug=spec)
    finally:
        s.close()
    assert before == after
    got = client.get(_url(spec), headers=auth, params={"project_id": pid}).json()
    for sec in (got, exported["security_review"]):
        assert sec["model"] == "opus" and sec["independent"] is True and sec["commit"] == "abc123"
        assert sec["not_true"] == [{"statement": "only an admin can delete", "item_id": "GRPH-1"}]
        assert sec["decisions"] == ["Is SSO in scope?"]
        f = sec["findings"][0]
        assert f["spec_part"] == "Rules" and f["confirmation"] == "test"
        assert f["recommendation"] == "check the role" and f["state"] == "open"


def test_older_review_names_changed_sections(client, auth, pid, spec):
    assert _record(client, auth, pid).status_code == 200
    s = SessionLocal()
    try:
        rows = docs._spec_rows(s, pid, spec)
        assert reviews.security_review(s, project_id=pid, slug=spec)["changed_sections"] == []
        old = reviews._section_hashes(docs.body_text(rows[-1]))
        new = reviews._section_hashes(docs.body_text(rows[-1]).replace("HttpOnly", "Secure"))
        assert [h for h in new if new[h] != old[h]] == ["Sessions"]
    finally:
        s.close()


def test_non_owner_cannot_accept_and_long_end_date_refused(client, auth, pid, spec):
    _record(client, auth, pid)
    fid = _finding_id(client, auth, pid)
    member = _member(pid, "w1", "member")
    soon = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    far = (datetime.now(timezone.utc) + timedelta(days=120)).isoformat()
    assert _state(client, member, pid, fid, state="accepted", reason="ok", until=soon
                  ).status_code == 403
    admin = _member(pid, "a1", "admin")
    refused = _state(client, admin, pid, fid, state="accepted", reason="ok", until=far)
    assert refused.status_code == 422 and "90" in refused.text
    ok = _state(client, admin, pid, fid, state="accepted", reason="ok", until=soon)
    assert ok.status_code == 200 and ok.json()["state"] == "accepted"


def test_agent_refused_and_accepted_risk_returns_to_open(client, auth, pid, spec):
    _record(client, auth, pid)
    fid = _finding_id(client, auth, pid)
    s = SessionLocal()
    try:
        with pytest.raises(reviews.NotPermitted):
            reviews.set_finding_state(
                s, project_id=pid, slug=spec, finding_id=fid, state="accepted",
                actor="agent:GRPH-A1", role="owner", reason="x",
                until=datetime.now(timezone.utc) + timedelta(days=5))
        view = reviews.set_finding_state(
            s, project_id=pid, slug=spec, finding_id=fid, state="accepted",
            actor="user:u", role="owner", reason="x",
            until=datetime.now(timezone.utc) + timedelta(days=5))
        assert view["state"] == "accepted"
        from app.models import SpecFinding
        f = s.get(SpecFinding, fid)
        later = datetime.now(timezone.utc) + timedelta(days=6)
        assert reviews.effective_state(f, later) == "open"
    finally:
        s.close()


def test_fixed_needs_an_item(client, auth, pid, spec):
    _record(client, auth, pid)
    fid = _finding_id(client, auth, pid)
    assert _state(client, auth, pid, fid, state="fixed").status_code == 422
    ok = _state(client, auth, pid, fid, state="fixed", item_id="GRPH-9")
    assert ok.json()["state"] == "fixed" and ok.json()["fixed_by_item"] == "GRPH-9"
