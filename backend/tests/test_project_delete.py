"""DELETE /api/projects/{id} (GRPH-2421): a person deletes a project and what it holds."""
import pytest

SEED_PW = "graphban"


@pytest.fixture()
def walk(client, auth):
    r = client.post("/api/projects", json={"name": "Doomed"}, headers=auth)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    r = client.post("/api/items", json={"title": "step", "project_id": pid, "status": "next",
                                        "touchpoints": ["a.py"]}, headers=auth)
    assert r.status_code == 201, r.text
    return {"pid": pid, "item": r.json()["id"]}


def test_owner_deletes_project_and_its_items(client, auth, walk):
    r = client.delete(f"/api/projects/{walk['pid']}", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] is True
    assert client.get(f"/api/projects/{walk['pid']}/counts", headers=auth).status_code in (403, 404)
    assert walk["pid"] not in [p["id"] for p in
                               client.get("/api/projects?include_archived=true", headers=auth).json()]
    assert client.get(f"/api/items/{walk['item']}", headers=auth).status_code == 404


def test_api_key_cannot_delete(client, auth, walk):
    r = client.post("/api/api-keys", json={"name": "agent", "scopes": ["read", "write"]}, headers=auth)
    key = r.json()["plaintext"]
    r = client.delete(f"/api/projects/{walk['pid']}", headers={"X-API-Key": key})
    assert r.status_code == 403
    assert client.get("/api/projects", headers=auth).status_code == 200
    assert walk["pid"] in [p["id"] for p in client.get("/api/projects", headers=auth).json()]


def test_unknown_project_is_404(client, auth):
    assert client.delete("/api/projects/nope", headers=auth).status_code == 404


def _db():
    from app.db import SessionLocal
    return SessionLocal()


def _login(client, email):
    r = client.post("/api/auth/login", json={"email": email, "password": SEED_PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _mcp(client, key):
    return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": "get_context", "arguments": {}}},
                       headers={"X-API-Key": key})


# ---- what is scoped to the project goes with it, never widened to global ---------------------

def test_a_key_scoped_to_the_project_is_gone_not_made_global(client, auth, walk):
    """A NULL project_id on api_keys means a global key: nulling it on delete would hand a key
    scoped to the dead project every project there is (the bounce on 67b2e716)."""
    from app.models import ApiKey

    r = client.post("/api/api-keys", json={"name": "scoped", "scopes": ["read", "write"],
                                           "project_id": walk["pid"]}, headers=auth)
    assert r.status_code == 201, r.text
    key_id, key = r.json()["id"], r.json()["plaintext"]
    assert _mcp(client, key).status_code == 200

    assert client.delete(f"/api/projects/{walk['pid']}", headers=auth).status_code == 200

    db = _db()
    try:
        assert db.get(ApiKey, key_id) is None
    finally:
        db.close()
    assert _mcp(client, key).status_code == 401


def test_project_memory_is_deleted_not_made_global(client, auth, walk):
    from sqlalchemy import select

    from app.models import MemoryShard
    from app.services import memory as mem_svc

    db = _db()
    try:
        own = mem_svc.add_memory(db, text_body="a lesson only the doomed project learned",
                                 project_id=walk["pid"], auto_triage=False).id
        # A shard of another project that merely credits the doomed one keeps living.
        credited = mem_svc.add_memory(db, text_body="core's shard crediting the doomed project",
                                      project_id="core", attributed_project_id=walk["pid"],
                                      auto_triage=False).id
        db.commit()
    finally:
        db.close()

    assert client.delete(f"/api/projects/{walk['pid']}", headers=auth).status_code == 200

    db = _db()
    try:
        assert db.get(MemoryShard, own) is None
        kept = db.get(MemoryShard, credited)
        assert kept is not None and kept.project_id == "core"
        assert kept.attributed_project_id is None
        assert not list(db.scalars(select(MemoryShard.id).where(
            MemoryShard.project_id.is_(None), MemoryShard.text.contains("doomed project learned"))))
    finally:
        db.close()


def test_no_row_is_left_pointing_at_nothing_or_widened(client, auth, walk):
    """Every column into `projects` but the cross-project credit is empty of the dead id, and
    no scoping column was turned NULL to get there."""
    from sqlalchemy import func, select

    from app.models import Project
    from app.services.projects import _CROSS_PROJECT_REFS

    table = Project.__table__
    scoping = [(c, fk.parent) for c in table.metadata.sorted_tables for fk in c.foreign_keys
               if fk.column.table is table and (c.name, fk.parent.name) not in _CROSS_PROJECT_REFS]
    db = _db()
    try:
        nulls_before = {(c.name, col.name): db.scalar(select(func.count()).select_from(c)
                                                      .where(col.is_(None)))
                        for c, col in scoping if col.nullable}
    finally:
        db.close()

    assert client.delete(f"/api/projects/{walk['pid']}", headers=auth).status_code == 200

    db = _db()
    try:
        for c, col in scoping:
            left = db.scalar(select(func.count()).select_from(c).where(col == walk["pid"]))
            assert left == 0, f"{c.name}.{col.name} still holds the deleted project"
            if col.nullable:
                q = select(func.count()).select_from(c).where(col.is_(None))
                if c.name == "events":  # the delete's own event is recorded on no project
                    q = q.where(c.c.action != "delete_project")
                now = db.scalar(q)
                assert now <= nulls_before[(c.name, col.name)], \
                    f"{c.name}.{col.name} was nulled instead of deleted"
    finally:
        db.close()


# ---- who may ---------------------------------------------------------------------------------

def test_a_member_who_is_not_owner_or_admin_gets_403(client, auth, walk):
    from app.models import Membership

    db = _db()
    try:
        db.add(Membership(user_id="u2", project_id=walk["pid"], role="member", access="write"))
        db.commit()
    finally:
        db.close()
    dana = _login(client, "dana@ascme-labs.com")
    r = client.delete(f"/api/projects/{walk['pid']}", headers=dana)
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "project.delete_needs_admin"
    assert client.get(f"/api/items/{walk['item']}", headers=auth).status_code == 200


def test_a_person_with_no_seat_on_the_project_gets_404(client, auth, walk):
    dana = _login(client, "dana@ascme-labs.com")
    r = client.delete(f"/api/projects/{walk['pid']}", headers=dana)
    assert r.status_code == 404, r.text
    assert client.get(f"/api/items/{walk['item']}", headers=auth).status_code == 200


def test_the_delete_is_recorded_as_an_event(client, auth, walk):
    from sqlalchemy import select

    from app.models import Event

    r = client.delete(f"/api/projects/{walk['pid']}", headers=auth)
    assert r.status_code == 200, r.text
    db = _db()
    try:
        ev = db.scalars(select(Event).where(Event.action == "delete_project",
                                            Event.target_id == walk["pid"])).all()
    finally:
        db.close()
    assert len(ev) == 1
    assert ev[0].actor_type == "user" and ev[0].target_type == "project"
    assert ev[0].project_id is None  # the project it is about is gone


def test_the_reply_is_what_gban_adopt_undo_reads(client, auth, walk):
    """`gban adopt --undo --delete-project` reports `project.deleted` from this reply."""
    r = client.delete(f"/api/projects/{walk['pid']}", headers=auth)
    assert r.json() == {"deleted": True, "id": walk["pid"], "tag": r.json()["tag"]}
    assert r.json()["tag"]
