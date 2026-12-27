"""GRPH-3188 (P152 S2) — the branch protection scanner, read by the box with its forge credential.

Pinned from the caller's side: `POST /api/platform/stack/branch-protection` and the repository
cell a reader then sees. The forge is an `httpx.MockTransport`; expected reasons are literals.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.config import settings
from app.services import branch_protection as bp
from app.services import scans as scans_svc
from tests.scan_topology_fixtures import seed_core_topology

TOKEN = "ghp_secretvalue0123456789"
REPO = "https://api.github.com/repos/acme/app"
FULL = {
    "required_pull_request_reviews": {"required_approving_review_count": 1},
    "allow_force_pushes": {"enabled": False},
    "allow_deletions": {"enabled": False},
    "enforce_admins": {"enabled": True},
}


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        seed_core_topology(s)
        yield s
    finally:
        s.close()


@pytest.fixture()
def remote(db, monkeypatch):
    from app.models import Project

    db.get(Project, "core").repo_url = "github.com/acme/app"
    db.commit()
    monkeypatch.setattr(settings, "github_token", TOKEN, raising=False)


def _forge(routes: dict, seen: list | None = None):
    """`routes`: path suffix → (status, body, headers) or an exception to raise."""
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = str(request.url).removeprefix(REPO)
        got = routes[path]
        if isinstance(got, Exception):
            raise got
        status, body, *rest = got
        headers = rest[0] if rest else {}
        return httpx.Response(status, json=body, headers=headers)
    return httpx.MockTransport(handle)


def _run(db, monkeypatch, routes: dict, seen: list | None = None) -> dict:
    return bp.scan(db, "core", "h1", transport=_forge(routes, seen))


def _cell(db) -> dict:
    comps = scans_svc.component_health(db, "core", head_sha="h1")["components"]
    return next(c for c in comps if c["id"] == "repo")["categories"]["branch_protection"]


def _row(db) -> dict:
    return scans_svc.scan_status(db, "core", path=".", head_sha="h1")["scans"][0]


REPO_OK = (200, {"default_branch": "main"})


def test_a_remote_with_no_protection_rules_records_findings_not_clean(db, remote, monkeypatch):
    seen: list = []
    out = _run(db, monkeypatch, {
        "": REPO_OK,
        "/branches/main/protection": (404, {"message": "Branch not protected"}),
    }, seen)
    assert out["result"] == "complete" and out["clean"] is False
    assert out["findings_recorded"] == 2
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert _cell(db)["state"] == "has_findings"


def test_a_fully_protected_branch_with_signed_commits_is_clean_at_the_commit(
        db, remote, monkeypatch):
    out = _run(db, monkeypatch, {
        "": REPO_OK,
        "/branches/main/protection": (200, FULL),
        "/branches/main/protection/required_signatures": (200, {"enabled": True}),
    })
    assert out["result"] == "complete" and out["clean"] is True
    assert _cell(db)["state"] == "clean_at_sha"


def test_each_absent_requirement_is_its_own_finding(db, remote, monkeypatch):
    out = _run(db, monkeypatch, {
        "": REPO_OK,
        "/branches/main/protection": (200, {"allow_force_pushes": {"enabled": True},
                                            "allow_deletions": {"enabled": True},
                                            "enforce_admins": {"enabled": False}}),
        "/branches/main/protection/required_signatures": (200, {"enabled": False}),
    })
    assert out["findings_recorded"] == 5
    summaries = {f["summary"] for f in bp.findings_for(
        "main", {"allow_force_pushes": {"enabled": True}}, False)}
    assert "default branch `main` allows force pushes" in summaries
    assert "default branch `main` does not require signed commits" in summaries


def test_a_project_with_no_remote_records_not_applicable(db, monkeypatch):
    from app.models import Project

    db.get(Project, "core").repo_url = None
    db.commit()
    out = bp.scan(db, "core", "h1")
    assert out["result"] == "not_applicable" and out["reason"] == "the project has no remote"
    assert _cell(db)["state"] == "not_applicable"


def test_no_forge_credential_records_incomplete_with_the_reason_never_clean(
        db, remote, monkeypatch):
    monkeypatch.setattr(settings, "github_token", "", raising=False)
    out = bp.scan(db, "core", "h1")
    assert out["result"] == "incomplete" and out["clean"] is False
    assert out["reason"].startswith("no forge credential")
    assert _cell(db)["state"] == "incomplete"


def test_a_credential_without_permission_records_incomplete_no_permission(
        db, remote, monkeypatch):
    out = _run(db, monkeypatch, {
        "": REPO_OK,
        "/branches/main/protection": (403, {"message": "Resource not accessible"}),
    })
    assert out["result"] == "incomplete" and out["reason"].startswith("no permission")


def test_a_hidden_404_is_no_permission_not_an_unprotected_branch(db, remote, monkeypatch):
    out = _run(db, monkeypatch, {
        "": REPO_OK, "/branches/main/protection": (404, {"message": "Not Found"})})
    assert out["result"] == "incomplete" and out["reason"].startswith("no permission")
    assert out["clean"] is False


def test_a_credential_that_fails_partway_records_incomplete_and_is_not_retried(
        db, remote, monkeypatch):
    seen: list = []
    out = _run(db, monkeypatch, {
        "": REPO_OK,
        "/branches/main/protection": (200, FULL),
        "/branches/main/protection/required_signatures": (401, {"message": "Bad credentials"}),
    }, seen)
    assert out["result"] == "incomplete"
    assert out["reason"] == "the forge credential was refused partway through the run (401)"
    assert len(seen) == 3


@pytest.mark.parametrize("status,headers,words", [
    (429, {}, "rate limited by the forge (429)"),
    (403, {"x-ratelimit-remaining": "0"}, "rate limited by the forge (403)"),
    (503, {}, "the forge is unavailable (503)"),
])
def test_rate_limit_and_an_unavailable_forge_are_incomplete_and_not_permission(
        db, remote, monkeypatch, status, headers, words):
    out = _run(db, monkeypatch, {
        "": REPO_OK, "/branches/main/protection": (status, {"message": "x"}, headers)})
    assert out["result"] == "incomplete" and out["reason"] == words
    assert not out["reason"].startswith("no permission")


def test_no_answer_at_all_is_unavailable(db, remote, monkeypatch):
    out = _run(db, monkeypatch, {"": httpx.ConnectError(f"boom {TOKEN}")})
    assert out["reason"] == "the forge is unavailable: no answer (ConnectError)"


def test_an_unreadable_answer_is_incomplete(db, remote, monkeypatch):
    out = _run(db, monkeypatch, {"": (200, ["not", "an", "object"])})
    assert out["result"] == "incomplete" and out["reason"].startswith(
        "the forge's answer could not be read")


def test_a_remote_on_another_forge_is_incomplete_not_clean(db, remote):
    from app.models import Project

    db.get(Project, "core").repo_url = "gitlab.com/acme/app"
    db.commit()
    out = bp.scan(db, "core", "h1")
    assert out["result"] == "incomplete" and "gitlab.com" in out["reason"]


def test_no_record_or_log_carries_the_token(db, remote, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    _run(db, monkeypatch, {
        "": REPO_OK,
        "/branches/main/protection": (200, FULL),
        "/branches/main/protection/required_signatures": (401, {"message": TOKEN}),
    })
    _run(db, monkeypatch, {"": httpx.ConnectError(f"boom {TOKEN}")})
    assert TOKEN not in json.dumps(_row(db), default=str)
    assert TOKEN not in caplog.text


def test_the_rest_route_reads_and_records_at_the_repository_cell(
        client, auth, remote, monkeypatch, db):
    monkeypatch.setattr(settings, "github_token", "", raising=False)
    key = client.post("/api/api-keys", json={"name": "bp"}, headers=auth).json()["plaintext"]
    r = client.post("/api/platform/stack/branch-protection",
                    json={"project_id": "core", "scanned_sha": "h1"},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["result"] == "incomplete" and body["category"] == "branch_protection"
    assert body["path"] == "." and body["scanner_id"] == "branch_protection"
