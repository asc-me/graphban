"""A bench run's key is bounded by the key that asked for it."""
from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import ApiKey
from app.security.apikey import verify_api_key
from app.services.bench import open_run  # noqa: F401  (the surface under test)
from tests.test_bench_runs import IDENT, TASKS, env  # noqa: F401


def _open(client, proj, headers):
    return client.post(f"/api/bench/runs?project_id={proj}", headers=headers,
                       json={**IDENT, "tasks": TASKS})


def _row(plaintext):
    from app.security.apikey import _hash_key
    with SessionLocal() as db:
        from sqlalchemy import select
        return db.scalar(select(ApiKey).where(ApiKey.hashed_key == _hash_key(plaintext)))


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
    ro = client.post("/api/api-keys", json={"name": "ro", "scopes": ["read"]},
                     headers=auth).json()["plaintext"]
    r = _open(client, env["proj"], {"X-API-Key": ro})
    assert r.status_code in (401, 403), r.text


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
