"""GRPH-1739: box API for per-project sync level, permission, queue and budget.

A non-admin is refused on every write. Dropping the admin check on
``PUT /api/sync/projects/{id}`` turns that refusal into a 422 for a bad level,
which fails ``test_a_non_admin_is_refused_on_every_write``.
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from app.config import settings
from app.db import SessionLocal
from app.models import SyncLink, SyncOutbox, SyncProject
from app.security import secrets
from app.services import items as items_svc
from app.services.project_sync_client import CONTRACT
from app.services import project_sync_client as client_mod
from app.services import project_sync_flush as flush
from app.services import project_sync_outbox as outbox
from tests.project_sync_fake import FakeConsole

CONSOLE = "https://console.example"
TOKEN = "gb_dep_PROJECT_SYNC_API_TOKEN_MUST_NOT_LEAK_7f3a"
BEA = "gb_dep_PROJECT_SYNC_API_BEA_TOKEN_MUST_NOT_LEAK_7f3a"
FAR = datetime(2099, 1, 1, tzinfo=timezone.utc)
T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _login(client, email):
    r = client.post("/api/auth/login", json={"email": email, "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _link(db, token=TOKEN):
    db.add(SyncLink(
        id="instance", console_url=CONSOLE, cloud_url=CONSOLE, token_enc=secrets.encrypt(token),
    ))
    db.commit()


def _stub_console(monkeypatch, body=None):
    payload = {"projects": []} if body is None else body

    def _get(url, headers=None, timeout=None, **kw):
        return httpx.Response(200, json=payload, request=httpx.Request("GET", str(url)))

    monkeypatch.setattr(httpx, "get", _get)


def _bind_transport(monkeypatch, fake: FakeConsole):
    real = client_mod._call

    def wrapped(db, method, path, **kwargs):
        kwargs["transport"] = fake.transport()
        return real(db, method, path, **kwargs)

    monkeypatch.setattr(client_mod, "_call", wrapped)


def _local(body, project_id="core"):
    rows = body["local"]
    return next(row for row in rows if row["project_id"] == project_id)


def test_get_reports_level_queue_and_unknown_as_unknown(client, auth, db, monkeypatch):
    _link(db)
    _stub_console(monkeypatch)
    db.add(SyncProject(
        local_project_id="core", cloud_project_id="cloud-1", sync_level="sync",
        cloud_permission="comments", last_push_result="unknown", last_push_reason="429",
    ))
    db.add(SyncOutbox(
        project_id="core", entity_type="item", entity_id="GRPH-1", version=1, hash="h",
        dirty_at=T0, first_dirty_at=T0, parked_reason="contract", change_class="edit",
    ))
    db.commit()
    body = client.get("/api/sync/projects", headers=auth).json()
    assert body["status"] == "ok"
    assert "projects" in body
    row = _local(body)
    assert row["sync_level"] == "sync"
    assert row["cloud_permission"] == "comments"
    assert row["last_push_result"] == "unknown"
    assert row["queued"] == 0
    assert row["parked"] == {"count": 1, "reasons": ["contract"]}
    assert row["held_by"] == "contract"
    assert row["backfill"]["state"] in ("running", "done", "parked", "refused")
    web = _local(body, "web")
    assert web["sync_level"] == "local" and web["last_push_result"] is None
    assert web["held_by"] is None


def test_a_non_admin_is_refused_on_every_write(client, auth, db):
    ops = _login(client, "ops@ascme-labs.com")
    flush.reset_runtime()
    try:
        # Invalid level is 422 for an admin and 403 for anyone else. The 403 is
        # the route's check: the service would answer 422 once the check is gone.
        assert client.put(
            "/api/sync/projects/core", headers=ops, json={"sync_level": "nope"},
        ).status_code == 403
        assert client.put(
            "/api/sync/projects/core", headers=auth, json={"sync_level": "nope"},
        ).status_code == 422
        assert client.put(
            "/api/sync/projects/core", headers=ops, json={"sync_level": "local"},
        ).status_code == 403
        assert client.post("/api/sync/projects/core/retry-parked", headers=ops).status_code == 403
        before = client.get("/api/sync/budget", headers=ops).json()
        assert before == {
            "bytes_per_min": settings.sync_flush_bytes_per_min,
            "requests_per_min": settings.sync_flush_requests_per_min,
        }
        refused = client.put(
            "/api/sync/budget", headers=ops, json={"bytes_per_min": 10, "requests_per_min": 1},
        )
        assert refused.status_code == 403
        assert client.get("/api/sync/budget", headers=auth).json() == before
        saved = client.put(
            "/api/sync/projects/core", headers=auth, json={"sync_level": "local"},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["project"]["sync_level"] == "local"
        missing = client.put(
            "/api/sync/projects/no-such", headers=auth, json={"sync_level": "local"},
        )
        assert missing.status_code == 404
    finally:
        flush.reset_runtime()


def test_permission_retry_and_budget_round_trip(client, auth, db):
    flush.reset_runtime()
    try:
        db.add(SyncProject(
            local_project_id="core", cloud_project_id="cloud-1", sync_level="sync",
            cloud_permission="comments",
        ))
        db.commit()
        item = items_svc.create_item(db, project_id="core", title="parked", status="next")
        captured = outbox.capture(
            db, project_id="core", entity_type="item", entity_id=item.key,
            change_class=outbox.CHANGE_STATUS, now=T0,
        )
        assert captured is not None, db.get(SyncProject, "core")
        captured.parked_reason = "too_large"
        db.commit()

        perm = client.put(
            "/api/sync/projects/core", headers=auth, json={"cloud_permission": "proposals"},
        )
        assert perm.status_code == 200, perm.text
        assert perm.json()["project"]["cloud_permission"] == "proposals"
        bad = client.put(
            "/api/sync/projects/core", headers=auth, json={"cloud_permission": "admin"},
        )
        assert bad.status_code == 422

        retried = client.post("/api/sync/projects/core/retry-parked", headers=auth)
        assert retried.status_code == 200, retried.text
        assert retried.json()["retried"] == 1
        with SessionLocal() as check:
            parked = check.get(SyncOutbox, ("core", "item", item.key))
            assert parked is not None and not (parked.parked_reason or "")

        negative = client.put(
            "/api/sync/budget", headers=auth, json={"bytes_per_min": -1, "requests_per_min": 1},
        )
        assert negative.status_code == 422
        updated = client.put(
            "/api/sync/budget", headers=auth, json={"bytes_per_min": 1000, "requests_per_min": 2},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json() == {"bytes_per_min": 1000, "requests_per_min": 2}
        assert client.get("/api/sync/budget", headers=auth).json()["requests_per_min"] == 2
    finally:
        flush.reset_runtime()


def test_create_in_org_and_tag_taken(client, auth, db, monkeypatch):
    fake = FakeConsole()
    fake.add_deployment(TOKEN, engineer="eng-ada", label="Ada")
    fake.add_deployment(BEA, engineer="eng-bea", label="Bea")
    _bind_transport(monkeypatch, fake)
    _link(db)
    owned = fake.handle(httpx.Request(
        "POST", f"{CONSOLE}/api/sync/projects",
        headers={
            "authorization": f"Bearer {BEA}",
            "x-sync-contract": CONTRACT,
            "content-type": "application/json",
        },
        json={"tag": "CP", "name": "Bea's copy"},
    ))
    assert owned.status_code == 201, owned.text
    taken = client.put(
        "/api/sync/projects/core", headers=auth,
        json={"sync_level": "sync", "create_in_org": True},
    )
    assert taken.status_code == 409, taken.text
    assert taken.json()["detail"] == "tag_taken"
    assert taken.json()["owner_label"] == "Bea"
    with SessionLocal() as check:
        assert check.get(SyncProject, "core") is None

    # A free tag registers and comes back as sync. Use web (tag WA), still free.
    created = client.put(
        "/api/sync/projects/web", headers=auth,
        json={"sync_level": "sync", "create_in_org": True},
    )
    assert created.status_code == 200, created.text
    assert created.json()["project"]["sync_level"] == "sync"
    assert created.json()["project"]["project_id"] == "web"
    with SessionLocal() as check:
        mapping = check.get(SyncProject, "web")
        assert mapping is not None and mapping.cloud_project_id
        assert mapping.sync_level == "sync"


def test_a_429_reports_held_by_retry_after_and_unknown(client, auth, db, monkeypatch):
    flush.reset_runtime()
    fake = FakeConsole()
    fake.add_deployment(TOKEN, engineer="eng-ada", label="Ada")
    _bind_transport(monkeypatch, fake)
    _stub_console(monkeypatch)
    _link(db)
    created = client_mod.register_project(db, tag="GRPH", name="Graphban", transport=fake.transport())
    assert created.status == "ok" and created.cloud_project_id
    db.add(SyncProject(
        local_project_id="core", cloud_project_id=created.cloud_project_id, sync_level="sync",
    ))
    item = items_svc.create_item(db, project_id="core", title="held", status="next")
    outbox.capture(
        db, project_id="core", entity_type="item", entity_id=item.key,
        change_class=outbox.CHANGE_STATUS, now=T0,
    )
    db.commit()
    try:
        fake.retry_after_once(30)
        assert flush.flush_once(db, now=FAR) == 0
        assert flush._PROCESS.not_before is not None
        assert flush._PROCESS.not_before > datetime.now(timezone.utc)
        body = client.get("/api/sync/projects", headers=auth).json()
        row = _local(body)
        assert row["held_by"] == "retry_after"
        assert row["last_push_result"] == "unknown"
        assert row["queued"] >= 1
        assert "retry_after" not in (row["parked"]["reasons"])
    finally:
        flush.reset_runtime()


def test_a_local_only_project_picks_a_cloud_project_without_touching_others(client, auth, db):
    """Settings and the wizard send one project's target. Other mappings stay."""
    db.add(SyncProject(local_project_id="core", cloud_project_id="cloud-1", sync_level="digests"))
    db.commit()
    # Digests on an unmapped project needs a target. Without one it is 422.
    assert client.put(
        "/api/sync/projects/web", headers=auth, json={"sync_level": "digests"},
    ).status_code == 422
    picked = client.put(
        "/api/sync/projects/web", headers=auth,
        json={"sync_level": "digests", "cloud_project_id": "cloud-2", "cloud_project_tag": "WA"},
    )
    assert picked.status_code == 200, picked.text
    assert picked.json()["project"]["sync_level"] == "digests"
    with SessionLocal() as check:
        web = check.get(SyncProject, "web")
        assert web is not None and web.cloud_project_id == "cloud-2"
        assert web.cloud_project_tag == "WA"
        core = check.get(SyncProject, "core")
        assert core is not None and core.cloud_project_id == "cloud-1"
    both = client.put(
        "/api/sync/projects/web", headers=auth,
        json={"sync_level": "sync", "cloud_project_id": "cloud-2", "create_in_org": True},
    )
    assert both.status_code == 422
    local_target = client.put(
        "/api/sync/projects/web", headers=auth,
        json={"sync_level": "local", "cloud_project_id": "cloud-2"},
    )
    assert local_target.status_code == 422


def test_a_syncing_project_is_not_repointed(client, auth, db):
    db.add(SyncProject(local_project_id="core", cloud_project_id="cloud-1", sync_level="sync"))
    db.commit()
    moved = client.put(
        "/api/sync/projects/core", headers=auth,
        json={"sync_level": "sync", "cloud_project_id": "cloud-9"},
    )
    assert moved.status_code == 422
    with SessionLocal() as check:
        assert check.get(SyncProject, "core").cloud_project_id == "cloud-1"


def test_a_refused_create_keeps_the_existing_mapping(client, auth, db, monkeypatch):
    """Create in org on a project that is already mapped does not drop its row."""
    fake = FakeConsole()
    fake.add_deployment(TOKEN, engineer="eng-ada", label="Ada")
    fake.add_deployment(BEA, engineer="eng-bea", label="Bea")
    _bind_transport(monkeypatch, fake)
    _link(db)
    db.add(SyncProject(local_project_id="core", cloud_project_id="cloud-1", sync_level="digests"))
    db.commit()
    fake.handle(httpx.Request(
        "POST", f"{CONSOLE}/api/sync/projects",
        headers={"authorization": f"Bearer {BEA}", "x-sync-contract": CONTRACT,
                 "content-type": "application/json"},
        json={"tag": "CP", "name": "Bea's copy"},
    ))
    client.put("/api/sync/projects/core", headers=auth,
               json={"sync_level": "sync", "create_in_org": True})
    with SessionLocal() as check:
        row = check.get(SyncProject, "core")
        assert row is not None and row.cloud_project_id == "cloud-1"


# --- GRPH-2660: the save returns at once; seeding runs off the request ---------------------

def _fake_records(n: int, prefix: str = "GRPH") -> list[dict]:
    return [{"type": "item", "id": f"{prefix}-{i}", "hash": f"sha256:{i:064x}"} for i in range(n)]


def _hashes(records: list[dict]) -> list[tuple[str, str, str]]:
    return [(r["type"], r["id"], r["hash"]) for r in records]


def _outbox_count(project_id: str) -> int:
    from sqlalchemy import func, select

    with SessionLocal() as check:
        return check.scalar(
            select(func.count()).select_from(SyncOutbox).where(SyncOutbox.project_id == project_id))


def test_a_5000_entity_save_returns_running_at_once_and_the_seed_then_completes(
        client, auth, db, monkeypatch):
    """Moving the seed back into the request puts rows on the outbox before the PUT
    returns, and the first count fails."""
    import time

    from app.services import project_sync_backfill as backfill
    from app.services import project_sync_payload as payload

    records = _fake_records(5000)
    monkeypatch.setattr(backfill, "list_entities", lambda _db, _pid: list(records))
    monkeypatch.setattr(payload, "backfill", lambda _db, _pid: list(records))
    # The status read lists hashes only (GRPH-2661).
    monkeypatch.setattr(backfill, "entity_hashes", lambda _db, _pid: _hashes(records))
    jobs: list[tuple] = []
    real_seed = backfill.seed_project
    monkeypatch.setattr(backfill, "seed_project", lambda *a, **kw: jobs.append((a, kw)))
    _stub_console(monkeypatch)
    _link(db)
    db.add(SyncProject(local_project_id="core", cloud_project_id="cloud-1", sync_level="digests"))
    db.commit()

    began = time.monotonic()
    saved = client.put("/api/sync/projects/core", headers=auth, json={"sync_level": "sync"})
    took = time.monotonic() - began
    assert saved.status_code == 200, saved.text
    assert took < 1.0, f"the save took {took:.2f}s"
    assert saved.json()["project"]["backfill"] == {"state": "running", "seeding": True}
    assert saved.json()["backfill"]["state"] == "running"
    assert "total" not in saved.json()["backfill"]
    with SessionLocal() as check:
        assert check.get(SyncProject, "core").sync_level == "sync"
    # Stored and committed, nothing seeded yet: the seed is the deferred job.
    assert _outbox_count("core") == 0
    assert jobs == [(("core",), {"resume": True})]

    # Resume queues every unconfirmed entity; the seed then finds each one queued.
    began = time.monotonic()
    assert real_seed("core", resume=True) == {"seeded": 0, "skipped": 0}
    assert time.monotonic() - began < 10
    assert _outbox_count("core") == 5000
    listed = _local(client.get("/api/sync/projects", headers=auth).json())
    assert listed["backfill"] == {"total": 5000, "confirmed": 0, "parked": 0, "state": "running"}
    # A second seed queues nothing twice.
    assert real_seed("core") == {"seeded": 0, "skipped": 0}
    assert _outbox_count("core") == 5000


def test_seeding_and_status_read_the_manifest_and_outbox_in_batched_queries(db, monkeypatch):
    """One query per entity (the old ``db.get`` loop) makes the large count climb."""
    from sqlalchemy import event

    from app.db import engine
    from app.models import SyncManifest
    from app.services import project_sync_backfill as backfill

    db.add(SyncProject(local_project_id="core", cloud_project_id="cloud-1", sync_level="sync"))
    db.commit()

    def measure(n: int) -> tuple[int, int]:
        records = _fake_records(n, prefix=f"N{n}")
        db.query(SyncOutbox).filter(SyncOutbox.project_id == "core").delete()
        db.query(SyncManifest).filter(SyncManifest.project_id == "core").delete()
        # Half confirmed, so both branches run.
        for record in records[: n // 2]:
            db.add(SyncManifest(project_id="core", entity_type="item", entity_id=record["id"],
                                hash=record["hash"], version=1))
        db.commit()
        monkeypatch.setattr(backfill, "list_entities", lambda _db, _pid: list(records))
        monkeypatch.setattr(backfill, "entity_hashes", lambda _db, _pid: _hashes(records))
        seen: list[str] = []

        def count(conn, cursor, statement, *args):
            seen.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            seeded, skipped = backfill._seed(db, "core", records, T0)
            db.flush()
            seed_queries = len([q for q in seen if not q.lstrip().upper().startswith("INSERT")])
            seen.clear()
            status = backfill.backfill_status(db, "core")
            status_queries = len(seen)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        db.commit()
        assert (seeded, skipped) == (n - n // 2, n // 2)
        assert status["total"] == n and status["confirmed"] == n // 2
        return seed_queries, status_queries

    small = measure(10)
    large = measure(600)
    assert large[0] <= small[0], (small, large)
    assert large[1] <= small[1], (small, large)
    assert large[1] <= 4


def test_a_request_that_dies_after_the_console_201_finishes_on_retry(client, auth, db, monkeypatch):
    """The mapping is committed as soon as the console answers. The retry finds it,
    registers nothing again, and finishes the link."""
    from app.services import project_sync_admin as admin

    fake = FakeConsole()
    fake.add_deployment(TOKEN, engineer="eng-ada", label="Ada")
    _bind_transport(monkeypatch, fake)
    _link(db)
    items_svc.create_item(db, project_id="web", title="to seed", status="next")
    calls: list[str] = []
    real_register = client_mod.register_project

    def counted(*a, **kw):
        calls.append("register")
        return real_register(*a, **kw)

    from app.services import project_sync_backfill as backfill
    monkeypatch.setattr(backfill, "register_project", counted)

    def dies(*a, **kw):
        raise RuntimeError("the request died after the console answered")

    real_view = admin.project_view
    monkeypatch.setattr(admin, "project_view", dies)
    with pytest.raises(RuntimeError):
        client.put("/api/sync/projects/web", headers=auth,
                   json={"sync_level": "sync", "create_in_org": True})
    with SessionLocal() as check:
        stored = check.get(SyncProject, "web")
        assert stored is not None and stored.cloud_project_id
        cloud_id = stored.cloud_project_id
    assert calls == ["register"]

    monkeypatch.setattr(admin, "project_view", real_view)
    retried = client.put("/api/sync/projects/web", headers=auth,
                         json={"sync_level": "sync", "create_in_org": True})
    assert retried.status_code == 200, retried.text
    assert retried.json()["project"]["sync_level"] == "sync"
    assert retried.json()["project"]["backfill"]["state"] == "running"
    assert calls == ["register"]
    with SessionLocal() as check:
        assert check.get(SyncProject, "web").cloud_project_id == cloud_id
    # The background seed ran after the retry's response.
    assert _outbox_count("web") >= 1


def test_unconfirmed_sharing_off_is_returned_with_the_project_row(client, auth, db, monkeypatch):
    """GRPH-3448: off here while the console last stored `on` is unconfirmed; a project that
    never shared, and one the console confirmed off, are not."""
    _link(db)
    _stub_console(monkeypatch)
    for pid, shared, reported in (
        ("core", False, "on"), ("web", False, None), ("infra", False, "off"),
    ):
        db.add(SyncProject(
            local_project_id=pid, cloud_project_id=f"cloud-{pid}", sync_level="sync",
            share_details=shared, reported_detail_sharing=reported))
    db.commit()
    body = client.get("/api/sync/projects", headers=auth).json()
    got = {r["project_id"]: r["share_details_unconfirmed"] for r in body["local"]
           if r["project_id"] in ("core", "web", "infra")}
    assert got == {"core": True, "web": False, "infra": False}
    # Status is the read a non-admin can make; the same facts have to be on it.
    status = {p["project_id"]: p for p in client.get("/api/sync/status", headers=auth).json()["projects"]}
    assert status["core"]["share_details_unconfirmed"] is True
    assert status["web"]["share_details_unconfirmed"] is False
    assert status["infra"]["share_details_unconfirmed"] is False
    assert status["core"]["effective_sync"] in ("full", "summaries")
