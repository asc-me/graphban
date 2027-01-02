"""GRPH-3465: which specs are reviewed — the proposed `security review` setting."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Project
from app.services import spec_reviews as svc

FILLER = ("This spec describes how the report page lays out its charts, colours and "
          "headings so that every team sees the same summary layout each week.")


@pytest.fixture()
def pid():
    s = SessionLocal()
    try:
        return s.scalars(select(Project.id)).first()
    finally:
        s.close()


def _idea(client, auth, pid, slug, body):
    res = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": slug, "title": slug, "body": body})
    assert res.status_code == 200, res.text


def _setting(client, auth, pid, slug):
    res = client.get(f"/api/specs/{slug}/security-review/setting",
                     headers=auth, params={"project_id": pid})
    assert res.status_code == 200, res.text
    return res.json()


def test_proposes_required_names_match_not_required_and_cannot_tell(client, auth, pid):
    _idea(client, auth, pid, "sign-in", f"# Sign in\n\nA person signs in with a password. {FILLER}\n")
    _idea(client, auth, pid, "report-layout", f"# Report\n\n{FILLER}\n")
    _idea(client, auth, pid, "tiny", "# Tiny\n\nok\n")
    a = _setting(client, auth, pid, "sign-in")
    assert a["required"] is True and a["source"] == "proposed"
    assert a["proposal"]["basis"] == "matched"
    assert any("sign-in" in m for m in a["proposal"]["matched"])
    b = _setting(client, auth, pid, "report-layout")
    assert b["required"] is False and b["proposal"]["matched"] == []
    c = _setting(client, auth, pid, "tiny")
    assert c["required"] is True and c["proposal"]["basis"] == "cannot tell"


def test_data_label_matches(client, auth, pid):
    body = (f"# Store\n\n{FILLER}\n\n```mermaid\nflowchart TD\n  %% type: architecture\n"
            "  A[App] --> B[(Db)]\n  %% data B: personal\n```\n")
    _idea(client, auth, pid, "store", body)
    got = _setting(client, auth, pid, "store")
    assert got["required"] is True
    assert any("personal" in m for m in got["proposal"]["matched"])


def test_off_needs_reason_and_shows_person(client, auth, pid):
    _idea(client, auth, pid, "report-layout", f"# Report\n\n{FILLER}\n")
    url = "/api/specs/report-layout/security-review/setting"
    bad = client.put(url, headers=auth, json={"project_id": pid, "required": False, "reason": " "})
    assert bad.status_code == 422
    assert _setting(client, auth, pid, "report-layout")["source"] == "proposed"
    ok = client.put(url, headers=auth, json={
        "project_id": pid, "required": False, "reason": "layout only"})
    assert ok.status_code == 200, ok.text
    got = _setting(client, auth, pid, "report-layout")
    assert got["required"] is False and got["reason"] == "layout only"
    assert got["set_by"].startswith("user:")
    again = client.put(url, headers=auth, json={"project_id": pid, "required": True})
    assert again.status_code == 200 and again.json()["reason"] == ""


def test_service_refuses_off_without_reason():
    s = SessionLocal()
    try:
        with pytest.raises(svc.errors.Validation):
            svc.set_review_required(s, project_id="x", slug="nope", required=False,
                                    actor="user:1")
    finally:
        s.close()


def test_waiting_lists_required_specs_with_no_review_on_their_newest_version(client, auth, pid):
    """GRPH-3468: `GET /api/specs/reviews/waiting` is what `--on spec-review` reads."""
    _idea(client, auth, pid, "waiting-sign-in",
          f"# Sign in\n\nA person signs in with a password. {FILLER}\n")
    _idea(client, auth, pid, "waiting-layout", f"# Report\n\n{FILLER}\n")
    res = client.get("/api/specs/reviews/waiting", headers=auth, params={"project_id": pid})
    assert res.status_code == 200, res.text
    slugs = [r["slug"] for r in res.json()["wanted"]]
    assert "waiting-sign-in" in slugs and "waiting-layout" not in slugs
    rec = client.post("/api/specs/waiting-sign-in/security-review", headers=auth, json={
        "project_id": pid, "commit": "abc123", "sound": ["hashing"], "not_checked": ["rate limits"],
        "independent": True})
    assert rec.status_code == 200, rec.text
    res = client.get("/api/specs/reviews/waiting", headers=auth, params={"project_id": pid})
    assert "waiting-sign-in" not in [r["slug"] for r in res.json()["wanted"]]
