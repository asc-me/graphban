"""Publish snapshot (GRPH-P135, GRPH-2650): a person names the runs; the snapshot is
versioned, carries the box CalVer and the time it was made, and holds no API key, agent id,
user or org name, or absolute file path."""
import json
import re

from app.db import SessionLocal
from app.models import Organization, OrgMembership, User
from app.services import bench_snapshot
from app.version import __version__


def _env(client, auth):
    proj = client.post("/api/projects", json={"name": "PubSrc"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "p", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    # A person has approved anthropic's terms (GRPH-2651): its rows are publishable.
    r = client.post(f"/api/bench/vendor-terms?project_id={proj}", headers=auth,
                    json={"vendor": "claude", "terms_url": "https://www.anthropic.com/legal"})
    assert r.status_code == 200, r.text
    return proj, key, {"X-API-Key": key}


def _post(client, proj, h, **over):
    body = {"vendor": "claude", "model": "opus", "binary_version": "2.1.37",
            "gbfleet_version": "2026.12.3", "suite_id": "template", "suite_version": "0.4.0",
            "outcomes": [{"task_id": "t1", "outcome": "check_green", "capabilities": ["B3"]}],
            **over}
    r = client.post(f"/api/bench/results?project_id={proj}", headers=h, json=body)
    assert r.status_code < 300, r.text
    return r.json()


def _publish(client, auth, proj, ids):
    return client.post(f"/api/bench/snapshot?project_id={proj}", headers=auth,
                       json={"run_ids": ids})


def test_a_person_names_the_runs_and_a_run_not_named_is_absent(client, auth):
    proj, _, h = _env(client, auth)
    named = _post(client, proj, h)
    other = _post(client, proj, h, model="sonnet")
    r = _publish(client, auth, proj, [named["id"]])
    assert r.status_code == 200, r.text
    snap = r.json()
    assert [row["id"] for row in snap["rows"]] == [named["id"]]
    assert other["id"] not in json.dumps(snap)
    assert snap["schema_version"] == bench_snapshot.SCHEMA_VERSION
    assert snap["box_version"] == __version__
    assert re.fullmatch(r"\d{4}\.\d{2}\.\d+", snap["box_version"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", snap["generated_at"])
    assert snap["snapshot_date"] == snap["generated_at"][:10]
    assert snap["redacted"] == []


def test_an_api_key_cannot_choose_what_is_published(client, auth):
    proj, _, h = _env(client, auth)
    run = _post(client, proj, h)
    r = client.post(f"/api/bench/snapshot?project_id={proj}", headers=h,
                    json={"run_ids": [run["id"]]})
    assert r.status_code == 401


def test_naming_no_runs_is_refused(client, auth):
    proj, _, _ = _env(client, auth)
    assert _publish(client, auth, proj, []).status_code == 422
    assert client.post(f"/api/bench/snapshot?project_id={proj}", headers=auth,
                       json={}).status_code == 422


def test_the_snapshot_holds_no_key_agent_id_name_or_path(client, auth):
    proj, key, h = _env(client, auth)
    with SessionLocal() as db:
        user = db.query(User).filter(User.email == "alex@ascme-labs.com").one()
        user_name, handle, email = user.name, user.handle, user.email
        org = Organization(id="org_pubtest", name="Zanzibar Widgets")
        db.add(org)
        db.flush()
        db.add(OrgMembership(org_id=org.id, user_id=user.id, handle="zanzi-handle"))
        db.commit()
    leaks = {
        "api_key": key,
        "vendor_key": "sk-ant-api03-abcdefghijklmnop",
        "agent_id": "GRPH-A60199",
        "user_name": user_name,
        "handle": handle,
        "email": email,
        "org_name": "Zanzibar Widgets",
        "org_handle": "zanzi-handle",
        "posix_path": "/Users/someone/work/graphban",
        "home_path": "~/bench/run",
        "linux_path": "/home/runner/x",
        "windows_path": "C:\\bench\\run",
    }
    runs = [
        _post(client, proj, h, model=f"opus {leaks['api_key']}"),
        _post(client, proj, h, model="m2", adapter=leaks["vendor_key"][:32]),
        _post(client, proj, h, model=f"run by {leaks['agent_id']}"),
        _post(client, proj, h, model=f"{leaks['user_name']}"),
        _post(client, proj, h, model=f"by {leaks['handle']}"),
        _post(client, proj, h, model=leaks["email"]),
        _post(client, proj, h, model=f"{leaks['org_name']} model"),
        _post(client, proj, h, model="m8", binary_version=leaks["org_handle"]),
        _post(client, proj, h, model="m9", suite_version=leaks["posix_path"][:32]),
        _post(client, proj, h, model="m10", gbfleet_version=leaks["home_path"]),
        _post(client, proj, h, model="m11", suite_id=leaks["linux_path"]),
        _post(client, proj, h, model="m12", binary_version=leaks["windows_path"]),
        _post(client, proj, h, model="clean"),
    ]
    snap = _publish(client, auth, proj, [r["id"] for r in runs]).json()
    text = json.dumps(snap)
    for what, value in leaks.items():
        for v in {value, value[:32]}:
            assert v not in text, what
            assert v.lower() not in text.lower(), what
    assert "/Users/" not in text and "/home/" not in text and "~/" not in text
    assert "GRPH-A" not in text and "_sk_" not in text and "sk-ant" not in text
    # Every leaking run is still listed; what was nulled is said, never what it held.
    assert len(snap["rows"]) == len(runs)
    assert len(snap["redacted"]) >= 12
    clean = next(r for r in snap["rows"] if r["model"] == "clean")
    assert clean["vendor"] == "anthropic" and clean["harness_version"] == "2.1.37"


def test_a_public_repo_suite_id_is_kept(client, auth):
    proj, _, h = _env(client, auth)
    run = _post(client, proj, h, suite_id="repo:asc-me/graphban", suite_version="7")
    snap = _publish(client, auth, proj, [run["id"]]).json()
    assert snap["rows"][0]["suite_id"] == "repo:asc-me/graphban"
    assert snap["redacted"] == []
