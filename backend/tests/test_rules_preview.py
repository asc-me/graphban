"""GRPH-2438 / PRD-P124 "Preview import": the level `gban adopt` shows, with nothing written.

`POST .../rules/import-runs/preview` runs the scan `.../import-runs/scan` runs and the level it
implies, and persists nothing. `adopt-trial` takes what the person was shown as `expect` and
applies nothing when the run now recommends otherwise.
"""
import pytest

from app.db import SessionLocal
from app.models import ImportFinding, ImportRun, Membership, RuleGuidance, RuleProposal
from app.services import rule_pack as P
from app.services import rule_toggles as T
from app.services import rules as R
from app.services import rules_recommend as rr

OWNER = "alex@ascme-labs.com"
OTHER = "dana@ascme-labs.com"
ENGINE = "build.engine_evidence"

#: A workflow whose tests run against a Postgres service: the parsers read an engine finding.
WF = """
name: ci
on: [pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest -q
    services:
      postgres: {image: "postgres:16"}
"""
FILES = {".github/workflows/ci.yml": WF}


@pytest.fixture()
def pack(client, monkeypatch):
    from app.services import rule_proposals as RP
    monkeypatch.setattr(RP, "FILE_READER", lambda repo, path, commit: True)
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=ENGINE, stage="build", title="Engine evidence", summary="s",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/items.py"),
        default_on=False, default_params={"path": "alembic/versions/", "engine": "postgres"}))
    monkeypatch.setattr(RP, "_PRIMITIVE_OF", {**RP._PRIMITIVE_OF, ENGINE: "evidence_required"})
    monkeypatch.setattr(P, "CURRENT", P.Pack(
        "t", "1.0.0", "1.0.0", "0.0.0", {}, {},
        {"exploratory": {"id": "exploratory", "title": "Exploratory", "version": "1",
                         "rules": {}},
         "standard": {"id": "standard", "title": "Standard", "version": "1",
                      "rules": {ENGINE: {"state": "on"}}}},
        []))
    rr.clear_cache()


def _login(client, email):
    r = client.post("/api/auth/login", json={"email": email, "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _project(client, h):
    return client.post("/api/projects", json={"name": "Rocket"}, headers=h).json()["id"]


def _rows(pid):
    with SessionLocal() as db:
        runs = db.query(ImportRun).filter_by(project_id=pid).count()
        return {"runs": runs,
                "findings": db.query(ImportFinding).join(
                    ImportRun, ImportRun.id == ImportFinding.run_id).filter(
                    ImportRun.project_id == pid).count(),
                "proposals": db.query(RuleProposal).filter_by(project_id=pid).count(),
                "guidance": db.query(RuleGuidance).filter_by(project_id=pid).count()}


def test_preview_names_a_level_for_a_repo_with_no_run_and_writes_nothing(client, pack):
    h = _login(client, OWNER)
    pid = _project(client, h)
    before = _rows(pid)
    assert before["runs"] == 0

    r = client.post(f"/api/projects/{pid}/rules/import-runs/preview",
                    json={"commit": "c1", "files": FILES}, headers=h)

    assert r.status_code == 200, r.text
    out = r.json()
    assert out["previewed"] is True and out["run_id"] is None
    assert out["level"]["profile"] == "standard"
    assert out["expect"] == {"profile": "standard", "tightenings": out["expect"]["tightenings"]}
    assert any((f.get("proposal") or {}).get("rule_id") == ENGINE for f in out["findings"])
    assert _rows(pid) == before
    # The recommendation endpoint still sees no run: the preview left none behind.
    rec = client.get(f"/api/projects/{pid}/rules/recommendation", headers=h).json()
    assert rec["run_id"] is None and rec["level"] is None

    # The real scan, run next, names the same level the preview did.
    run = client.post(f"/api/projects/{pid}/rules/import-runs/scan",
                      json={"commit": "c1", "files": FILES}, headers=h).json()
    real = client.get(f"/api/projects/{pid}/rules/recommendation",
                      params={"run_id": run["id"]}, headers=h).json()
    assert rr.expect_of(real) == out["expect"]


def test_a_caller_the_scan_refuses_gets_the_same_refusal_from_the_preview(client, pack):
    h = _login(client, OWNER)
    pid = _project(client, h)
    other = _login(client, OTHER)
    body = {"commit": "c1", "files": FILES}

    def both():
        s = client.post(f"/api/projects/{pid}/rules/import-runs/scan", json=body, headers=other)
        p = client.post(f"/api/projects/{pid}/rules/import-runs/preview", json=body,
                        headers=other)
        return s, p

    scan, prev = both()  # no seat on the project
    assert scan.status_code >= 400
    assert (prev.status_code, prev.json()) == (scan.status_code, scan.json())

    with SessionLocal() as db:  # a read-only seat
        db.add(Membership(user_id="u2", project_id=pid, role="member", access="read"))
        db.commit()
    scan, prev = both()
    assert scan.status_code == 403, scan.text
    assert (prev.status_code, prev.json()) == (scan.status_code, scan.json())
    assert _rows(pid)["runs"] == 0


def _scan(client, h, pid):
    r = client.post(f"/api/projects/{pid}/rules/import-runs/scan",
                    json={"commit": "c1", "files": FILES}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _engine_on(pid):
    with SessionLocal() as db:
        return T.resolve(db, ENGINE, pid)["on"]["value"]


def test_adopt_trial_with_a_drifted_expect_applies_nothing_and_names_both(client, pack):
    h = _login(client, OWNER)
    pid = _project(client, h)
    run = _scan(client, h, pid)
    shown = {"profile": "exploratory", "tightenings": []}

    r = client.post(f"/api/projects/{pid}/rules/adopt-trial",
                    json={"run_id": run, "expect": shown}, headers=h)

    assert r.status_code == 200, r.text
    out = r.json()
    assert out["applied"] is False and out["drift"] is True
    assert out["previewed"] == shown and out["now"]["profile"] == "standard"
    assert _engine_on(pid) is False
    profiles = client.get("/api/rules/profiles", params={"project_id": pid}, headers=h).json()
    assert (profiles.get("applied") or {}).get("profile") != "standard"


def test_adopt_trial_with_the_matching_expect_applies_as_before(client, pack):
    h = _login(client, OWNER)
    pid = _project(client, h)
    prev = client.post(f"/api/projects/{pid}/rules/import-runs/preview",
                       json={"commit": "c1", "files": FILES}, headers=h).json()
    run = _scan(client, h, pid)

    r = client.post(f"/api/projects/{pid}/rules/adopt-trial",
                    json={"run_id": run, "expect": prev["expect"]}, headers=h)

    assert r.status_code == 200, r.text
    out = r.json()
    assert out["drift"] is False and out["level"] == "standard"
    assert ENGINE in out["applied"]
    assert _engine_on(pid) is True
