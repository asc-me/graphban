"""GRPH-3469: a required spec with no review of its current text is waiting, and is waiting
again after its text changes; the new review names the sections read and the findings carried."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Project

BODY = ("# Sign in\n\n## Rules\n- a person signs in with a password and a session cookie\n\n"
        "## Sessions\n- cookies are HttpOnly and expire after a day of no use by anyone\n")


@pytest.fixture()
def pid():
    s = SessionLocal()
    try:
        return s.scalars(select(Project.id)).first()
    finally:
        s.close()


def _idea(client, auth, pid, body):
    res = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "edit-sign-in", "title": "Sign in", "body": body})
    assert res.status_code == 200, res.text


def _waiting(client, auth, pid):
    res = client.get("/api/specs/reviews/waiting", headers=auth, params={"project_id": pid})
    assert res.status_code == 200, res.text
    return [r["slug"] for r in res.json()["wanted"]]


def _review(client, auth, pid, **extra):
    res = client.post("/api/specs/edit-sign-in/security-review", headers=auth, json={
        "project_id": pid, "commit": "abc123", "sound": ["cookies"],
        "not_checked": ["rate limits"], **extra})
    assert res.status_code == 200, res.text
    return res.json()


def test_spec_is_waiting_again_after_a_text_change_and_review_names_what_it_read(
        client, auth, pid):
    _idea(client, auth, pid, BODY)
    assert "edit-sign-in" in _waiting(client, auth, pid)
    first = _review(client, auth, pid, findings=[
        {"severity": "medium", "summary": "sessions never end", "spec_part": "Sessions"}])
    assert sorted(first["sections_read"]) == ["(introduction)", "Rules", "Sessions"]
    assert first["carried_forward"] == []
    assert "edit-sign-in" not in _waiting(client, auth, pid)

    _idea(client, auth, pid, BODY.replace("HttpOnly", "HttpOnly and Secure"))
    assert "edit-sign-in" in _waiting(client, auth, pid)

    second = _review(client, auth, pid)
    assert second["sections_read"] == ["Sessions"]
    assert [f["summary"] for f in second["carried_forward"]] == ["sessions never end"]
    assert second["carried_forward"][0]["version_read"] == first["spec_version"]
    assert "edit-sign-in" not in _waiting(client, auth, pid)
