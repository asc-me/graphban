"""A bench run's key is bounded by the key that asked for it."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import ApiKey, Project
from app.security.apikey import verify_api_key
from app.services.bench import open_run  # noqa: F401  (the surface under test)
from tests.test_bench_runs import IDENT, TASKS, env  # noqa: F401


def _open(client, proj, headers):
    return client.post(f"/api/bench/runs?project_id={proj}", headers=headers,
                       json={**IDENT, "tasks": TASKS})


def _row(plaintext):
    from app.security.apikey import _hash_key
    with SessionLocal() as db:
        return db.scalar(select(ApiKey).where(ApiKey.hashed_key == _hash_key(plaintext)))


def _projects_and_keys():
    with SessionLocal() as db:
        return (db.scalar(select(func.count()).select_from(Project)),
                db.scalar(select(func.count()).select_from(ApiKey)))


def test_run_key_has_the_asking_keys_owner_scopes_and_end(client, auth, env):
    from datetime import datetime, timezone
    asker = _row(env["key"])
    soon = datetime.now(timezone.utc) + timedelta(hours=2)
    with SessionLocal() as db:
        db.get(ApiKey, asker.id).expires_at = soon
        db.commit()
    out = _open(client, env["proj"], env["h"]).json()
    run_key = _row(out["api_key"])
    assert (run_key.owner_kind, run_key.owner_id) == (asker.owner_kind, asker.owner_id)
    assert set(run_key.scopes) <= set(asker.scopes)
    ends = run_key.expires_at if run_key.expires_at.tzinfo else run_key.expires_at.replace(tzinfo=timezone.utc)
    assert ends <= soon


def test_a_key_without_write_cannot_open_a_run(client, auth, env):
    """404, the reach refusal every key write route gives (GRPH-3415), not a 403."""
    ro = client.post("/api/api-keys", json={"name": "ro", "scopes": ["read"]},
                     headers=auth).json()["plaintext"]
    before = _projects_and_keys()
    r = _open(client, env["proj"], {"X-API-Key": ro})
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "project not found"
    assert _projects_and_keys() == before


def test_run_key_is_refused_once_the_asking_key_is_revoked(client, auth, env):
    out = _open(client, env["proj"], env["h"]).json()
    with SessionLocal() as db:
        assert verify_api_key(db, out["api_key"]) is not None
        db.get(ApiKey, _row(env["key"]).id).revoked = True
        db.commit()
        assert verify_api_key(db, out["api_key"]) is None


def test_a_run_key_cannot_open_another_run(client, env):
    out = _open(client, env["proj"], env["h"]).json()
    r = client.post(f"/api/bench/runs?project_id={out['project_id']}",
                    headers={"X-API-Key": out["api_key"]}, json={**IDENT, "tasks": TASKS})
    assert r.status_code in (401, 403), r.text


def _mint(client, auth, *, project_id, scopes):
    return client.post("/api/api-keys", headers=auth,
                       json={"name": "bounded", "scopes": scopes, "project_id": project_id}
                       ).json()["plaintext"]


def test_a_key_pinned_to_one_project_cannot_open_a_run_on_another(client, auth, env):
    """Reach is the asking key's, not the person's. The owner can write both."""
    other = client.post("/api/projects", json={"name": "BenchOther"}, headers=auth).json()["id"]
    pinned = _mint(client, auth, project_id=env["proj"], scopes=["read", "write"])
    refused = _open(client, other, {"X-API-Key": pinned})
    assert refused.status_code == 404, refused.text
    home = _open(client, env["proj"], {"X-API-Key": pinned})
    assert home.status_code == 200, home.text


def test_an_unscoped_key_still_opens_on_a_project_its_owner_can_write(client, auth, env):
    other = client.post("/api/projects", json={"name": "BenchElsewhere"}, headers=auth).json()["id"]
    r = _open(client, other, env["h"])
    assert r.status_code == 200, r.text


def test_a_write_only_key_mints_a_run_key_without_read(client, auth, env):
    write_only = _mint(client, auth, project_id=env["proj"], scopes=["write"])
    r = _open(client, env["proj"], {"X-API-Key": write_only})
    assert r.status_code == 200, r.text
    minted = set(_row(r.json()["api_key"]).scopes)
    assert minted <= {"write"}
    assert "read" not in minted
