"""GRPH-3470: the Security review section — checked and found sound, and not checked."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Project, SpecReview

BODY = ("# Auth flow\n\n## Rules\n- only an admin can delete\n\n```mermaid\nflowchart TD\n"
        "  %% type: user-flow\n  A[Start] --> B[Done]\n```\n")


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


def test_a_spec_with_no_review_says_not_reviewed(client, auth, pid, spec):
    res = client.get(_url(spec), headers=auth, params={"project_id": pid})
    assert res.status_code == 200
    assert res.json()["status"] == "Not reviewed"


def test_a_review_with_both_lists_is_recorded_and_shown(client, auth, pid, spec):
    res = client.post(_url(spec), headers=auth, json={
        "project_id": pid, "commit": "abc123",
        "sound": ["session cookies are HttpOnly"], "not_checked": ["rate limiting"]})
    assert res.status_code == 200, res.text
    got = client.get(_url(spec), headers=auth, params={"project_id": pid}).json()
    assert got["status"] == "Reviewed"
    assert got["sound"] == ["session cookies are HttpOnly"]
    assert got["not_checked"] == ["rate limiting"]
    assert got["commit"] == "abc123"


@pytest.mark.parametrize("missing", ["sound", "not_checked"])
def test_a_review_without_a_sound_or_not_checked_list_is_refused(client, auth, pid, spec, missing):
    body = {"project_id": pid, "commit": "abc123", "sound": ["a"], "not_checked": ["b"]}
    for value in ([], [" "]):
        res = client.post(_url(spec), headers=auth, json={**body, missing: value})
        assert res.status_code == 422 and missing in res.text
    body.pop(missing)
    assert client.post(_url(spec), headers=auth, json=body).status_code == 422
    s = SessionLocal()
    try:
        assert s.scalars(select(SpecReview)).first() is None
    finally:
        s.close()


def test_a_review_of_an_unknown_spec_is_not_found(client, auth, pid):
    res = client.post(_url("nope"), headers=auth, json={
        "project_id": pid, "commit": "c", "sound": ["a"], "not_checked": ["b"]})
    assert res.status_code == 404
