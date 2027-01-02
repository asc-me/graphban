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
    assert r.json() == {"deleted": True, "id": walk["pid"], "tag": r.json()["tag"],
                        "cloud_project_id": None}
    assert r.json()["tag"]


# ---- what holds the project's id WITHOUT a foreign key (the bounce on 0f9347ce) --------------

def _names_a_project(col) -> bool:
    """A column that can hold a project's id or name: 'project' in its name and a text or JSON
    type. Counts (`platform_rule_rollups.projects_on`) are not that."""
    from sqlalchemy import JSON, String, Text

    return "project" in col.name.lower() and isinstance(col.type, (String, Text, JSON))


def _unlinked_columns():
    """Columns naming a project that the walk from `projects` cannot reach.

    Reachable is transitive, not just a direct edge: `_purge_rows` follows every foreign key
    into a doomed row, so a composite key into `prds` (grill_turns, grill_dimensions,
    prd_versions, verdicts, prd_request_links — GRPH-2537) is reached through `prds` and taken
    with it. Only a column with no foreign key into any reachable table is genuinely unlinked.
    """
    from app.models import Project

    table = Project.__table__
    reachable = {table}
    frontier = [table]
    while frontier:
        grown = []
        for t in table.metadata.sorted_tables:
            if t in reachable:
                continue
            if any(fk.column.table in reachable for fk in t.foreign_keys):
                reachable.add(t)
                grown.append(t)
        frontier = grown
    return {(t.name, c.name) for t in table.metadata.sorted_tables for c in t.columns
            if _names_a_project(c) and t is not table
            and not any(fk.column.table in reachable for fk in c.foreign_keys)}


def test_every_column_naming_a_project_is_purged_or_kept_by_name():
    """A table that gains a project-id column with no foreign key is not reached by the walk
    from `projects`. It must be listed as purged, or kept with a reason, before this passes."""
    from app.services import projects as svc

    purged = set(svc._UNLINKED_PROJECT_REFS)
    kept = set(svc._KEPT_PROJECT_REFS)
    scrubbed = set(svc._SCRUBBED_PROJECT_REFS)
    found = _unlinked_columns()
    unaccounted = found - purged - kept - scrubbed
    assert not unaccounted, (
        f"{sorted(unaccounted)} can hold a project id with no foreign key into projects: "
        "delete_project neither removes it nor names it as kept")
    assert not (purged & kept) and not (purged & scrubbed) and not (kept & scrubbed)
    stale = (purged | kept | scrubbed) - found
    assert not stale, f"{sorted(stale)} is listed but is no longer such a column"
    assert all(reason.strip() for reason in svc._KEPT_PROJECT_REFS.values())


def _row_for(table, column, project_id):
    """A row of `table` whose `column` is `project_id`, every other required column filled."""
    import datetime as dt

    from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text

    values = {}
    for c in table.columns:
        if c.name == column:
            values[c.name] = project_id
        elif c.foreign_keys:
            continue  # set by the caller
        elif c.primary_key and isinstance(c.type, String):
            values[c.name] = f"pk-{project_id}"
        elif c.primary_key or c.nullable or c.default is not None or c.server_default is not None:
            continue
        elif isinstance(c.type, (String, Text)):
            values[c.name] = "x"
        elif isinstance(c.type, DateTime):
            values[c.name] = dt.datetime.now(dt.timezone.utc)
        elif isinstance(c.type, Boolean):
            values[c.name] = False
        elif isinstance(c.type, Integer):
            values[c.name] = 1
        elif isinstance(c.type, JSON):
            values[c.name] = {}
    return values


def _count(db, table, column, project_id):
    from sqlalchemy import func, select

    return db.scalar(select(func.count()).select_from(table).where(table.c[column] == project_id))


def test_rows_holding_the_project_id_without_a_foreign_key_are_deleted(client, auth, walk):
    """One row per unlinked table for the doomed project and one for another id: the first is
    gone, the second is not (the purge is by project, not by table)."""
    from app.models import Installation, PrdLink, Project
    from app.services import projects as svc

    tables = Project.__table__.metadata.tables
    other = "not-the-doomed-project"
    db = _db()
    try:
        # prd_link_messages needs a link to hang on; one between two of core's PRDs, so the
        # walk from the doomed project does not reach the message by the link.
        db.add(PrdLink(id="plk_probe", prd_a_id="X-P1", prd_b_id="X-P2",
                       project_a_id="core", project_b_id="core"))
        # installation_grants hangs on an installation, which is the org's and outlives the
        # project (GRPH-2845).
        db.add(Installation(id="ins_probe", connector="github"))
        db.flush()
        parents = {"alerts": {"user_id": "u1"}, "prd_link_messages": {"link_id": "plk_probe"},
                   "installation_grants": {"installation_id": "ins_probe"}}
        for name, column in svc._UNLINKED_PROJECT_REFS + tuple(svc._KEPT_PROJECT_REFS):
            if not column.endswith("project_id"):
                continue  # names and the console's tag ride on a row inserted by its id column
            if (name, column) == ("sync_project", "cloud_project_id"):
                continue
            if (name, column) == ("prd_specs", "spec_project"):
                continue  # pinned through a PRD; see test_a_pin_of_a_deleted_projects_spec_goes
            for n, pid in enumerate((walk["pid"], other)):
                extra = dict(parents.get(name, {}))
                # The filed item lives in another project. filed_from_project_id names
                # the one about to be deleted, and that row is not the doomed
                # project's to lose (GRPH-2577). project_id is a real foreign key, so
                # the generic row builder leaves it out.
                # A filed PRD is the same (GRPH-2914).
                if (name, column) in (("items", "filed_from_project_id"),
                                      ("prds", "filed_from_project_id")):
                    extra["project_id"] = "core"
                    extra["number"] = 880_000 + n
                row = _row_for(tables[name], column, pid)
                row.update(extra)
                db.execute(tables[name].insert().values(**row))
        db.commit()
        for name, column in svc._UNLINKED_PROJECT_REFS:
            if (name, column) == ("prd_specs", "spec_project"):
                continue
            assert _count(db, tables[name], column, walk["pid"]) == 1, name
    finally:
        db.close()

    assert client.delete(f"/api/projects/{walk['pid']}", headers=auth).status_code == 200

    db = _db()
    try:
        for name, column in svc._UNLINKED_PROJECT_REFS:
            if (name, column) == ("prd_specs", "spec_project"):
                continue
            assert _count(db, tables[name], column, walk["pid"]) == 0, \
                f"{name}.{column} still holds the deleted project"
            assert _count(db, tables[name], column, other) == 1, \
                f"{name}: the delete took another project's row"
        # Kept on purpose, by name: the spend, the withdrawal the next sync owes
        # the console, and a filed item's or PRD's provenance of the linking project.
        for name in ("llm_call_spans", "spec_publish"):
            assert _count(db, tables[name], "project_id", walk["pid"]) == 1, name
        for name in ("items", "prds"):
            assert _count(db, tables[name], "filed_from_project_id", walk["pid"]) == 1, name
            assert _count(db, tables[name], "filed_from_project_id", other) == 1, name
        assert db.get(Installation, "ins_probe") is not None  # only its grant went
    finally:
        db.close()


def test_prd_children_on_a_composite_key_go_with_the_project(client, auth, walk):
    """grill_turns, grill_dimensions, prd_versions, verdicts and prd_request_links hold
    project_id on a composite foreign key into prds (GRPH-2537), not a plain column, so they
    are not in _UNLINKED_PROJECT_REFS. The walk from projects reaches them through prds:
    deleting the project takes its PRD's children and leaves another project's. This is the
    fact the guard's transitive reachability rests on, proved here against a real delete rather
    than assumed from the foreign key alone."""
    from sqlalchemy import func, select

    from app.models import GrillDimension, GrillTurn, PrdRequestLink, PrdVersion, Verdict
    from app.services import prds as prds_svc
    from app.services import requests as requests_svc

    db = _db()
    try:
        for pid in (walk["pid"], "core"):
            prd = prds_svc.create_prd(db, title=f"spec {pid}", project_id=pid)
            req = requests_svc.create_request(db, type_="feature", title=f"req {pid}",
                                              project_id=pid)
            prds_svc.link_request(db, prd, req.id)
            db.add(GrillTurn(prd_id=prd.id, project_id=pid, seq=1, role="agent", text="q?"))
            db.add(GrillDimension(prd_id=prd.id, project_id=pid, dimension="scope_edges",
                                  outcome="resolved"))
            db.add(Verdict(prd_id=prd.id, project_id=pid, outcome="pass"))
        db.commit()
    finally:
        db.close()

    assert client.delete(f"/api/projects/{walk['pid']}", headers=auth).status_code == 200

    db = _db()
    try:
        for model in (GrillTurn, GrillDimension, PrdVersion, Verdict, PrdRequestLink):
            gone = select(func.count()).select_from(model).where(
                model.project_id == walk["pid"])
            kept = select(func.count()).select_from(model).where(model.project_id == "core")
            assert db.scalar(gone) == 0, f"{model.__tablename__} survived the delete"
            assert db.scalar(kept) >= 1, f"{model.__tablename__}: the delete took core's row"
    finally:
        db.close()


def test_a_project_recreated_under_the_same_name_finds_nothing_of_the_old_one(client, auth, walk):
    """The id is a slug of the name, so adopt, undo --delete-project, adopt again gets the same
    id. What the first project left must not be waiting for the second."""
    from sqlalchemy import select

    from app.models import (CodeSyncState, DocumentChunk, Machine, Prd, RecommendationMark,
                            SyncProject, SyncState, User, WatcherReport)
    from app.services import documents, harness, machines

    pid = walk["pid"]
    r = client.post("/api/prds", json={"title": "Spec", "project_id": pid,
                                       "body": "## Goal\n\nsecret baseline\n"}, headers=auth)
    assert r.status_code == 201, r.text
    prd_id = r.json()["id"]
    db = _db()
    try:
        # A PRD baseline chunk cites (prd_id, version) and has no document row, by design.
        db.add(DocumentChunk(project_id=pid, kind="prd", prd_id=prd_id, heading="Goal",
                             text="secret baseline", version="v1.0", content_hash="h",
                             extractor_version="1", governing=True))
        db.add(WatcherReport(project_id=pid, watcher="GRPH-stuck", event="cycle",
                             every_seconds=60))
        db.add(CodeSyncState(project_id=pid, manifest={"a.py": "hash"}))
        db.add(SyncProject(local_project_id=pid, cloud_project_id="cloud-doomed"))
        db.add(SyncState(project_id=pid, prd_id=prd_id, file_name="spec.md", last_hash="h"))
        db.commit()
        harness.mark_card(db, user_id="u1", scope="project", scope_id=pid, card_key="card",
                          evidence_hash="e", action="dismiss")
        harness.mark_card(db, user_id="u1", scope="project", scope_id="core", card_key="card",
                          evidence_hash="e", action="dismiss")
        machines.report(db, db.get(User, "u1"), machine_id="m-1", project=pid, lines=[])
        machines.report(db, db.get(User, "u1"), machine_id="m-1", project="core", lines=[])
        db.commit()
        assert documents.search_docs(db, pid, "secret baseline")["results"]
    finally:
        db.close()

    r = client.delete(f"/api/projects/{pid}", headers=auth)
    assert r.status_code == 200, r.text
    # The console's copy is not reached by a local delete; the reply says there is one.
    assert r.json()["cloud_project_id"] == "cloud-doomed"

    r = client.post("/api/projects", json={"name": "Doomed"}, headers=auth)
    assert r.status_code == 201, r.text
    assert r.json()["id"] == pid

    db = _db()
    try:
        found = documents.search_docs(db, pid, "secret baseline", include_drafts=True)
        assert found["results"] == []
        assert not list(db.scalars(select(DocumentChunk.id).where(DocumentChunk.project_id == pid)))
        assert db.get(WatcherReport, (pid, "GRPH-stuck")) is None
        assert db.get(CodeSyncState, pid) is None  # else: "your code graph is already pushed"
        assert db.get(SyncProject, pid) is None  # else: mapped to a cloud project it never chose
        assert db.get(SyncState, (pid, prd_id)) is None
        assert not list(db.scalars(select(Prd.id).where(Prd.project_id == pid)))
        marks = {m.scope_id for m in db.scalars(select(RecommendationMark))}
        assert pid not in marks and "core" in marks
        machine = db.scalar(select(Machine).where(Machine.machine_id == "m-1"))
        assert pid not in machine.projects and "core" in machine.projects
    finally:
        db.close()


# ---- permanent delete is an admin's act; an owner archives (GRPH-2500) ----------------------

def test_an_owner_who_is_not_an_admin_is_refused_and_told_to_archive(client, auth):
    """ops@ owns the project it made but is no admin of this box: the delete is refused with a
    reason naming archive, and the project is whole."""
    ops = _login(client, "ops@ascme-labs.com")
    r = client.post("/api/projects", json={"name": "Ops own"}, headers=ops)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    r = client.delete(f"/api/projects/{pid}", headers=ops)
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "project.delete_needs_admin"
    assert "archive" in r.json()["detail"].lower()
    assert pid in [p["id"] for p in client.get("/api/projects", headers=ops).json()]
    # Archive is still the owner's to do.
    r = client.post(f"/api/projects/{pid}/archive", json={"reason": "done"}, headers=ops)
    assert r.status_code == 200, r.text


def test_an_admin_who_owns_the_project_deletes_it(client, auth, walk):
    """alex is the box's operator: the permanent delete stands for an admin."""
    r = client.delete(f"/api/projects/{walk['pid']}", headers=auth)
    assert r.status_code == 200, r.text


def test_the_owner_refusal_is_the_admin_check(client, auth, monkeypatch):
    """Sabotage guard: with the admin check forced true the owner's delete goes through, so the
    refusal above is the admin check and nothing else."""
    from app.services import projects as projects_svc

    ops = _login(client, "ops@ascme-labs.com")
    pid = client.post("/api/projects", json={"name": "Ops two"}, headers=ops).json()["id"]
    monkeypatch.setattr(projects_svc, "may_delete_permanently", lambda *a, **k: True)
    assert client.delete(f"/api/projects/{pid}", headers=ops).status_code == 200


def test_a_hosted_org_owner_is_an_admin_and_a_plain_org_member_is_not(client, monkeypatch):
    from app.config import settings
    from app.models import Project, User
    from app.security import authz
    from app.services import projects as projects_svc

    roles = {"u1": "owner", "u3": "member"}
    monkeypatch.setattr(settings, "hosted_mode", True)
    monkeypatch.setattr(authz, "org_role",
                        lambda db, uid, org: roles.get(uid) if org == "org-del" else None)
    project = Project(id="p-hosted-del", name="Hosted del", tag="HDEL", org_id="org-del")
    db = _db()
    try:
        assert projects_svc.may_delete_permanently(db, db.get(User, "u1"), project)
        assert not projects_svc.may_delete_permanently(db, db.get(User, "u3"), project)
        project.org_id = None  # a hosted project with no org has no org admin
        assert not projects_svc.may_delete_permanently(db, db.get(User, "u1"), project)
    finally:
        db.close()


def test_a_pin_of_a_deleted_projects_spec_goes_and_another_projects_pin_stays(
        client, auth, walk):
    """A cross-project pin (GRPH-3264) records the spec's home project in
    `prd_specs.spec_project`. Deleting that home project removes the pin, since there is no
    spec left to rely on; a pin into another project, and the PRD's own rows, stay."""
    from sqlalchemy import func, select

    from app.models import PrdSpec
    from app.services import prds as prds_svc

    db = _db()
    try:
        prd = prds_svc.create_prd(db, title="relies", project_id="core")
        for home, slug in ((walk["pid"], "gone"), ("elsewhere", "stays")):
            db.add(PrdSpec(id=f"pin-{slug}", project_id="core", prd_id=prd.id, slug=slug,
                           relies_on="1.0", produces="", settled_version=0,
                           spec_project=home))
        db.commit()
    finally:
        db.close()

    assert client.delete(f"/api/projects/{walk['pid']}", headers=auth).status_code == 200

    db = _db()
    try:
        left = set(db.scalars(select(PrdSpec.id).where(PrdSpec.project_id == "core")))
        assert "pin-gone" not in left and "pin-stays" in left
        assert db.scalar(select(func.count()).select_from(PrdSpec).where(
            PrdSpec.spec_project == walk["pid"])) == 0
    finally:
        db.close()
