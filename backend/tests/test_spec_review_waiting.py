"""GRPH-3469: a required spec with no review of its current text is waiting, and is waiting
again after its text changes; the new review names the sections read and the findings carried."""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Project

_ROOT = Path(__file__).resolve().parents[2]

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
        "not_checked": ["rate limits"], "independent": True, **extra})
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
    assert first["rechecked"] == []
    assert "edit-sign-in" not in _waiting(client, auth, pid)

    _idea(client, auth, pid, BODY.replace("HttpOnly", "HttpOnly and Secure"))
    assert "edit-sign-in" in _waiting(client, auth, pid)

    second = _review(client, auth, pid)
    assert second["sections_read"] == ["Sessions"]
    assert [f["summary"] for f in second["rechecked"]] == ["sessions never end"]
    assert second["carried_forward"] == []
    assert "edit-sign-in" not in _waiting(client, auth, pid)


def _finding_id(client, auth, pid, summary):
    res = client.get("/api/specs/edit-sign-in/security-review", headers=auth,
                     params={"project_id": pid})
    assert res.status_code == 200, res.text
    match = [f["id"] for f in res.json()["findings"] if f["summary"] == summary]
    assert match, res.json()["findings"]
    return match[0]


def test_open_findings_are_rechecked_and_closed_ones_are_carried(client, auth, pid):
    """Open findings are covered again; only closed ones are carried, with the version read.
    A finding the new review records again is not carried."""
    _idea(client, auth, pid, BODY)
    first = _review(client, auth, pid, findings=[
        {"severity": "medium", "summary": "sessions never end", "spec_part": "Sessions"},
        {"severity": "low", "summary": "cookie has no expiry", "spec_part": "Sessions"},
        {"severity": "low", "summary": "rules omit lockout", "spec_part": "Rules"}])
    closed = _finding_id(client, auth, pid, "cookie has no expiry")
    again = _finding_id(client, auth, pid, "rules omit lockout")
    for fid in (closed, again):
        res = client.post(f"/api/specs/edit-sign-in/security-review/findings/{fid}/state",
                          headers=auth, json={"project_id": pid, "state": "corrected"})
        assert res.status_code == 200, res.text

    _idea(client, auth, pid, BODY.replace("HttpOnly", "HttpOnly and Secure"))
    second = _review(client, auth, pid, findings=[
        {"severity": "low", "summary": "rules omit lockout", "spec_part": "Rules"}])
    assert [f["summary"] for f in second["rechecked"]] == [
        "sessions never end", "rules omit lockout"]
    assert [f["summary"] for f in second["carried_forward"]] == ["cookie has no expiry"]
    assert second["carried_forward"][0]["version_read"] == first["spec_version"]
    carried_ids = {f["id"] for f in second["carried_forward"]}
    assert closed in carried_ids and again not in carried_ids


def test_the_reviewer_is_told_the_four_design_review_duties():
    """The prompt and the skill name the attackers, the project's rules, the as-built check,
    and the after-edit read. GRPH-3797: they no longer ask the reviewer to check the
    controls the project chose; that list lives only in the cloud console."""
    skill = (_ROOT / "cli/src/gban/skills/graphban-spec-review/SKILL.md").read_text()
    watcher = (_ROOT / "fleet/src/gbfleet/watcher.py").read_text()
    start = watcher.index("SPEC_REVIEW_PROMPT = (")
    prompt = watcher[start:watcher.index("class SpecReviewView", start)]
    prompt = prompt.replace('"\n', "").replace('"', "")
    for text in (skill, prompt):
        flat = " ".join(text.split())
        for phrase in (
            "no account",
            "another organization",
            "read-only member",
            "stolen key or session",
            "narrow key",
            "linked project",
            "leaves out",
            "harness and custom rules",
            "accepted as built",
            "each statement against the code",
            "sections_read",
            "finding still open",
        ):
            assert phrase in flat, phrase
        assert "controls the project" not in flat
