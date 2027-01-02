"""GRPH-2537: a linked box takes PRD ids from the console and rewrites a stored id when
the console renumbers it. An unlinked box still mints and never rewrites (PRD-13).
GRPH-2673: an unseeded console counter answers low ids; the box refuses an answer it
already holds or one at or below its floor, and mints provisionally instead.
GRPH-2682: the box sends that floor with the ids request (GBC-630), so a current console
answers above it in one request and a provisional PRD is renamed on the next allocation.

Reservation blocks are not here. The contract does not state their wire shape, so the
allocator stays ``POST /api/sync/specs/ids``.
"""
import json

import pytest
from sqlalchemy import select

from app.models import (
    Drain,
    DrainScope,
    Event,
    GrillDimension,
    GrillTurn,
    Item,
    Prd,
    PrdLink,
    PrdRenumber,
    PrdRequestLink,
    PrdVersion,
    Project,
    RemoteSpec,
    Request,
    SyncLink,
    SyncOutbox,
    SyncProject,
    SyncState,
    Verdict,
)
from app.security import secrets
from app.services import code_sync, spec_id_claims, spec_ids
from app.services import prds as prd_svc
from app.services import project_sync_client as psc
from app.services import project_sync_outbox as outbox
from app.services import spec_publish, spec_pull
from tests.project_sync_fake import FakeConsole
from tests.decompose_call import decompose_mcp

URL = "https://console.example"
TOKEN = "gb_sync_PINNED_KEY_2537"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _fake(monkeypatch) -> FakeConsole:
    fake = FakeConsole()
    fake.features["specs"] = True
    fake.add_deployment(TOKEN, engineer="eng-s", label="box-s")
    fake.install(monkeypatch)
    return fake


def _link(db):
    """`linked` reads the cloud URL. Spec calls read the deployment token, not the old key."""
    code_sync.set_link(db, cloud_url=URL, api_key=TOKEN, org="Acme")
    row = db.get(SyncLink, "instance")
    row.console_url = URL
    row.token_enc = secrets.encrypt(TOKEN)
    db.commit()


def _project(client, auth, name):
    return client.post("/api/projects", headers=auth, json={"name": name}).json()


def _map(db, fake, local_id, cloud_id):
    db.merge(SyncProject(local_project_id=local_id, cloud_project_id=cloud_id))
    db.commit()
    fake.specs.reach(cloud_id, TOKEN)


def _silence(client, auth, db, fake, keep: set[str]):
    """Other projects must not publish, and a pull has to name a console project for each."""
    for other in client.get("/api/projects", headers=auth).json():
        if other["id"] in keep:
            continue
        client.put(
            f"/api/projects/{other['id']}/publish-to-org", headers=auth, json={"specs": False})
        _map(db, fake, other["id"], f"cp_seed_{other['id']}")


def _create(client, auth, db, project_id, title):
    resp = client.post(
        "/api/prds", headers=auth, json={"title": title, "project_id": project_id})
    assert resp.status_code == 201, resp.text
    # The request committed on its own connection. This session's open transaction
    # would keep reading the snapshot from before that commit.
    db.commit()
    row = prd_svc.get_prd(db, resp.json()["id"])
    assert row is not None, resp.json()
    return row


def test_two_creates_against_one_console_project_get_different_ids(
        client, auth, db, monkeypatch):
    fake = _fake(monkeypatch)
    _link(db)
    alpha = _project(client, auth, "Box Alpha")
    beta = _project(client, auth, "Box Beta")
    _map(db, fake, alpha["id"], "cp_shared")
    _map(db, fake, beta["id"], "cp_shared")
    _silence(client, auth, db, fake, {alpha["id"], beta["id"]})

    first = _create(client, auth, db, alpha["id"], "One")
    second = _create(client, auth, db, beta["id"], "Two")
    assert first.id != second.id
    assert {first.id, second.id} == {"PRD-1", "PRD-2"}
    assert first.spec_id_provisional is False and second.spec_id_provisional is False
    ids_posts = [r for r in fake.requests if r["path"] == "/api/sync/specs/ids"]
    assert len(ids_posts) == 2
    assert all(r["headers"].get("x-cloud-project") == "cp_shared" for r in ids_posts)


def test_two_projects_on_one_box_can_each_hold_prd_1(client, auth, db, monkeypatch):
    fake = _fake(monkeypatch)
    _link(db)
    alpha = _project(client, auth, "Local One")
    beta = _project(client, auth, "Local Two")
    _map(db, fake, alpha["id"], "cp_one")
    _map(db, fake, beta["id"], "cp_two")

    first = _create(client, auth, db, alpha["id"], "Same number")
    second = _create(client, auth, db, beta["id"], "Same number")
    assert first.id == second.id == "PRD-1"
    assert first.number == second.number == 1
    db.expire_all()
    # A bare stored id is ambiguous. The composite key is the identity.
    assert db.get(Prd, "PRD-1") is None
    assert db.get(Prd, (alpha["id"], "PRD-1")).title == "Same number"
    assert db.get(Prd, (beta["id"], "PRD-1")).project_id == beta["id"]
    # Versions stay on the project that owns them. A join on the id alone would mix the two.
    owned = db.get(Prd, (alpha["id"], "PRD-1"))
    assert [v.project_id for v in owned.versions] == [alpha["id"]]
    assert db.get(Prd, (beta["id"], "PRD-1")).versions[0].project_id == beta["id"]


def test_another_projects_copy_does_not_consume_a_mint(client, auth, db):
    """Unlinked, the stored id is the rendered key, and it is unique per project."""
    alpha = _project(client, auth, "Mint Alpha")
    beta = _project(client, auth, "Mint Beta")
    tag = db.get(Project, beta["id"]).tag
    taken = f"{tag}-P1"
    db.add(Prd(
        id=taken, number=1, project_id=alpha["id"], title="held next door",
        status="draft", version="v0.1", body="", linked=[],
    ))
    db.commit()
    made = _create(client, auth, db, beta["id"], "Mine")
    assert made.id == taken and made.number == 1
    assert db.get(Prd, (alpha["id"], taken)) is not None


def _hang_references(db, project_id, other_project, stored_id, other_id):
    """Rows a renumber has to move: item, baseline version, grill, verdict, request link,
    drain scope, a cross-project link, a successor, and a queued spec."""
    db.add(Item(
        id="it-2537", project_id=project_id, number=1, title=f"implements {stored_id}",
        description=f"see {stored_id} for the spec", prd_id=stored_id, touchpoints=[],
    ))
    version = db.scalar(select(PrdVersion).where(
        PrdVersion.project_id == project_id, PrdVersion.prd_id == stored_id))
    version.note = f"baseline of {stored_id}"
    version.is_baseline = True
    db.add(GrillTurn(
        prd_id=stored_id, project_id=project_id, seq=1, role="user", text="answered"))
    db.add(GrillDimension(
        prd_id=stored_id, project_id=project_id, dimension="problem", outcome="resolved"))
    db.add(Verdict(
        prd_id=stored_id, project_id=project_id, outcome="met", reasoning="cites it"))
    db.add(Request(
        id="rq-2537", project_id=project_id, number=1, type="feature", title="ask"))
    # The link's request foreign key is checked on insert. Flush the request first so
    # the link is not written ahead of the row it names.
    db.flush()
    db.add(PrdRequestLink(project_id=project_id, prd_id=stored_id, request_id="rq-2537"))
    db.add(Drain(id="drn-2537", project_id=project_id, name="main", tiers={}, allows=[]))
    db.add(DrainScope(id="dsc-2537", drain_id="drn-2537", prd_id=stored_id))
    db.add(PrdLink(
        id="plk-2537", prd_a_id=stored_id, prd_b_id=other_id,
        project_a_id=project_id, project_b_id=other_project, status="pending"))
    successor = db.get(Prd, (project_id, other_id))
    # The successor lives in the other project; supersedes is on a same-project row.
    sibling = Prd(
        id="PRD-80", number=80, project_id=project_id, title=f"follows {stored_id}",
        status="draft", version="v0.1", body=f"replaces {stored_id}", linked=[],
        supersedes_prd_id=stored_id,
    )
    db.add(sibling)
    outbox.queue_spec(db, project_id=project_id, doc_id=stored_id, base_hash="h-old")
    db.commit()
    return successor


def _notice_lists_its_citations(notice: dict) -> None:
    """The page and the sync status both read ``message``. It names old, new, and each citation."""
    message = notice["message"]
    assert notice["old_id"] in message and notice["new_id"] in message
    citations = notice["citations"]
    if not citations:
        assert "No citation was changed." in message
        return
    for citation in citations:
        assert f"{citation['where']} ({citation['id']})" in message


def test_a_renumber_rewrites_every_reference_and_keeps_the_map(client, auth, db, monkeypatch):
    fake = _fake(monkeypatch)
    _link(db)
    home = _project(client, auth, "Rewrite Home")
    other = _project(client, auth, "Rewrite Other")
    _map(db, fake, home["id"], "cp_home")
    _map(db, fake, other["id"], "cp_other")
    _silence(client, auth, db, fake, {home["id"], other["id"]})
    original = _create(client, auth, db, home["id"], "PRD-1 in the title")
    neighbour = _create(client, auth, db, other["id"], "neighbour")
    assert original.id == "PRD-1"
    original.title = "About PRD-1"
    original.body = "The spec PRD-1 says so, and PRD-10 must stay."
    db.commit()
    _hang_references(db, home["id"], other["id"], original.id, neighbour.id)

    citations = spec_id_claims.rewrite_prd_id(db, home["id"], "PRD-1", "PRD-9")
    db.commit()
    spec_ids.note_renumber(db, home["id"], "PRD-1", "PRD-9", citations)
    db.expire_all()

    assert db.get(Prd, (home["id"], "PRD-1")) is None
    moved = db.get(Prd, (home["id"], "PRD-9"))
    assert moved is not None and moved.spec_id_provisional is False
    assert moved.title == "About PRD-9"
    assert "PRD-9 says so" in moved.body and "PRD-10" in moved.body
    assert db.get(Item, "it-2537").prd_id == "PRD-9"
    assert "PRD-9" in db.get(Item, "it-2537").title
    version = db.scalar(select(PrdVersion).where(
        PrdVersion.project_id == home["id"], PrdVersion.is_baseline.is_(True)))
    assert version.prd_id == "PRD-9" and "PRD-9" in version.note
    assert db.scalar(select(GrillTurn.prd_id).where(GrillTurn.project_id == home["id"])) == "PRD-9"
    assert db.scalar(select(GrillDimension.prd_id).where(
        GrillDimension.project_id == home["id"])) == "PRD-9"
    assert db.scalar(select(Verdict.prd_id).where(Verdict.project_id == home["id"])) == "PRD-9"
    link = db.get(PrdRequestLink, (home["id"], "PRD-9", "rq-2537"))
    assert link is not None
    assert db.get(PrdRequestLink, (home["id"], "PRD-1", "rq-2537")) is None
    assert db.get(DrainScope, "dsc-2537").prd_id == "PRD-9"
    paired = db.get(PrdLink, "plk-2537")
    assert paired.prd_a_id == "PRD-9" and paired.prd_b_id == neighbour.id
    sibling = db.get(Prd, (home["id"], "PRD-80"))
    assert sibling.supersedes_prd_id == "PRD-9" and sibling.title == "follows PRD-9"
    queued = db.get(SyncOutbox, (home["id"], "spec", "PRD-9"))
    assert queued is not None and db.get(SyncOutbox, (home["id"], "spec", "PRD-1")) is None
    # The neighbour's own PRD-1 (a different console project) was not rewritten.
    assert db.get(Prd, (other["id"], neighbour.id)) is not None

    where = {c["where"] for c in citations}
    assert {"prds.title", "prds.body", "prd_versions.note", "items.title", "items.description"} <= where
    row = db.scalar(select(PrdRenumber).where(PrdRenumber.project_id == home["id"]))
    assert (row.old_id, row.new_id, row.console_spec) == ("PRD-1", "PRD-9", "pending")
    event = db.scalar(select(Event).where(
        Event.project_id == home["id"], Event.action == "prd_renumbered"))
    assert event.target_id == "PRD-9"
    assert event.meta["old_id"] == "PRD-1" and event.meta["new_id"] == "PRD-9"

    # A second renumber inserts another row. The first row stays the first map.
    again = spec_id_claims.rewrite_prd_id(db, home["id"], "PRD-9", "PRD-10")
    db.commit()
    spec_ids.note_renumber(db, home["id"], "PRD-9", "PRD-10", again)
    db.expire_all()
    rows = list(db.scalars(select(PrdRenumber).where(
        PrdRenumber.project_id == home["id"]).order_by(PrdRenumber.id)))
    assert [(r.old_id, r.new_id) for r in rows] == [("PRD-1", "PRD-9"), ("PRD-9", "PRD-10")]
    assert db.get(Prd, (home["id"], "PRD-10")) is not None
    assert "PRD-10" in db.get(Prd, (home["id"], "PRD-10")).title

    # Both notices stay on the renamed PRD's page and on the project sync status until
    # a person dismisses each one. The first row was not updated by the second renumber.
    rendered = db.get(Prd, (home["id"], "PRD-10")).key
    page = client.get(f"/api/prds/{rendered}/renumbers", headers=auth).json()
    assert [(n["old_id"], n["new_id"]) for n in page] == [
        ("PRD-1", "PRD-9"), ("PRD-9", "PRD-10")]
    assert "Renamed PRD-9 to PRD-10" in page[1]["message"]
    assert "prds.title (PRD-1)" in page[0]["message"]
    assert "items.title (it-2537)" in page[0]["message"]
    for notice in page:
        _notice_lists_its_citations(notice)
    status = client.get("/api/sync/status", headers=auth).json()
    home_notices = [n for n in status["renumbers"] if n["project_id"] == home["id"]]
    open_ids = [(n["old_id"], n["new_id"]) for n in home_notices]
    assert open_ids == [("PRD-1", "PRD-9"), ("PRD-9", "PRD-10")]
    for notice in home_notices:
        _notice_lists_its_citations(notice)
    gone = client.post(
        f"/api/prds/{rendered}/renumbers/{page[1]['id']}/dismiss", headers=auth)
    assert gone.status_code == 200
    db.expire_all()
    after = client.get(f"/api/prds/{rendered}/renumbers", headers=auth).json()
    assert [(n["old_id"], n["new_id"]) for n in after] == [("PRD-1", "PRD-9")]
    status = client.get("/api/sync/status", headers=auth).json()
    still = [n for n in status["renumbers"] if n["project_id"] == home["id"]]
    assert [(n["old_id"], n["new_id"]) for n in still] == [("PRD-1", "PRD-9")]


def test_a_renumber_moves_only_its_own_projects_sync_state(client, auth, db, monkeypatch):
    """Both projects hold PRD-1 and both have synced (GRPH-3149)."""
    _fake(monkeypatch)
    _link(db)
    home = _project(client, auth, "Sync Home")
    other = _project(client, auth, "Sync Other")
    for project in (home, other):
        db.add(Prd(id="PRD-1", project_id=project["id"], number=1, title="Shared", body="b"))
        db.add(SyncState(project_id=project["id"], prd_id="PRD-1", file_name="PRD-1.md",
                         last_hash="h", object_hash="o"))
    db.commit()
    spec_id_claims.rewrite_prd_id(db, home["id"], "PRD-1", "PRD-9")
    db.commit()
    rows = {(s.project_id, s.prd_id): (s.file_name, s.last_hash, s.object_hash)
            for s in db.scalars(select(SyncState))}
    # The moved row forgets the object's hash: the file still names PRD-1 and is written again.
    assert rows == {(home["id"], "PRD-9"): ("PRD-1.md", "h", ""),
                    (other["id"], "PRD-1"): ("PRD-1.md", "h", "o")}


def test_an_unlinked_box_never_rewrites_a_prd_id(client, auth, db):
    project = _project(client, auth, "Offline Mint")
    made = _create(client, auth, db, project["id"], "Local")
    stored = made.id
    with pytest.raises(spec_ids.SpecIdError, match="unlinked"):
        spec_id_claims.rewrite_prd_id(db, project["id"], stored, "PRD-4")
    db.expire_all()
    assert db.get(Prd, (project["id"], stored)) is not None
    assert db.get(Prd, (project["id"], "PRD-4")) is None
    assert list(db.scalars(select(PrdRenumber))) == []


def test_offline_create_is_provisional_and_renamed_before_push(client, auth, db, monkeypatch):
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Provisional")
    _map(db, fake, project["id"], "cp_prov")
    _silence(client, auth, db, fake, {project["id"]})
    real = psc.allocate_spec_id
    state = {"n": 0}

    def flaky(*args, **kwargs):
        state["n"] += 1
        if state["n"] == 1:
            return psc.SpecResult(status="unknown", reason="offline")
        return real(*args, **kwargs)

    monkeypatch.setattr(psc, "allocate_spec_id", flaky)
    made = _create(client, auth, db, project["id"], "While offline")
    assert made.spec_id_provisional is True
    provisional = made.id
    made.title = f"draft {provisional}"
    db.commit()

    out = spec_publish.publish_specs(db, cloud_url=URL, api_key=TOKEN)
    db.expire_all()
    renamed = db.get(Prd, (project["id"], "PRD-1"))
    assert renamed is not None and renamed.spec_id_provisional is False
    assert db.get(Prd, (project["id"], provisional)) is None
    assert out["published"] == ["PRD-1"] and "failed" not in out
    wire = json.loads(fake.specs.bodies[-1])
    assert wire["prd_id"] == "PRD-1" and "parent_hash" not in wire
    assert f"draft {provisional}" not in renamed.title and "PRD-1" in renamed.title
    notice = db.scalar(select(PrdRenumber).where(PrdRenumber.project_id == project["id"]))
    assert (notice.old_id, notice.new_id) == (provisional, "PRD-1")
    assert any(r["path"] == "/api/sync/specs/ids" for r in fake.requests)


def test_a_provisional_id_is_not_pushed_while_the_allocator_is_down(
        client, auth, db, monkeypatch):
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Still Offline")
    _map(db, fake, project["id"], "cp_down")
    _silence(client, auth, db, fake, {project["id"]})
    monkeypatch.setattr(
        psc, "allocate_spec_id",
        lambda *a, **k: psc.SpecResult(status="unknown", reason="offline"))
    made = _create(client, auth, db, project["id"], "Stays")
    stored = made.id
    out = spec_publish.publish_specs(db, cloud_url=URL, api_key=TOKEN)
    db.expire_all()
    assert out["published"] == []
    assert fake.specs.bodies == []
    row = db.get(Prd, (project["id"], stored))
    assert row is not None and row.spec_id_provisional is True
    assert list(db.scalars(select(PrdRenumber))) == []


def test_pull_settles_whether_the_console_still_holds_the_old_id(
        client, auth, db, monkeypatch):
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Settle")
    _map(db, fake, project["id"], "cp_settle")
    _silence(client, auth, db, fake, {project["id"]})
    made = _create(client, auth, db, project["id"], "Held then gone")
    assert made.id == "PRD-1"
    assert spec_publish.publish_specs(db, cloud_url=URL, api_key=TOKEN)["published"] == ["PRD-1"]
    spec_id_claims.rewrite_prd_id(db, project["id"], "PRD-1", "PRD-9")
    db.commit()
    spec_ids.note_renumber(db, project["id"], "PRD-1", "PRD-9", [])

    pulled = spec_pull.pull_specs(db, cloud_url=URL, api_key=TOKEN)
    assert "failed" not in pulled
    db.expire_all()
    notice = db.scalar(select(PrdRenumber).where(PrdRenumber.new_id == "PRD-9"))
    assert notice.console_spec == "held"
    assert "still holds a spec under PRD-1" in spec_ids.notice_dict(notice)["message"]
    remote = db.get(RemoteSpec, (project["id"], "PRD-1"))
    assert remote is not None and remote.not_on_console_at is None

    # The console no longer serves the old id. The sync still succeeds, and the notice says so.
    notice.console_spec = "pending"
    db.commit()
    fake.specs.console_purge("cp_settle", "PRD-1")
    pulled = spec_pull.pull_specs(db, cloud_url=URL, api_key=TOKEN)
    assert "failed" not in pulled
    db.expire_all()
    notice = db.scalar(select(PrdRenumber).where(PrdRenumber.new_id == "PRD-9"))
    assert notice.console_spec == "absent"
    rendered = spec_ids.notice_dict(notice)
    message = rendered["message"]
    assert "holds no spec under PRD-1" in message
    assert "local citations of PRD-1 point at nothing" in message
    _notice_lists_its_citations(rendered)


def test_a_pull_without_the_old_id_says_the_console_holds_nothing(
        client, auth, db, monkeypatch):
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Absent")
    _map(db, fake, project["id"], "cp_absent")
    _silence(client, auth, db, fake, {project["id"]})
    made = _create(client, auth, db, project["id"], "Never pushed")
    # The rewrite updates the primary key in SQL. The instance this session holds is
    # stale after that; read the id before, and do not touch the instance after.
    old_id = made.id
    spec_id_claims.rewrite_prd_id(db, project["id"], old_id, "PRD-9")
    db.commit()
    spec_ids.note_renumber(db, project["id"], old_id, "PRD-9", [])
    pulled = spec_pull.pull_specs(db, cloud_url=URL, api_key=TOKEN)
    assert "failed" not in pulled
    db.expire_all()
    notice = db.scalar(select(PrdRenumber).where(PrdRenumber.project_id == project["id"]))
    assert notice.console_spec == "absent"
    assert db.get(RemoteSpec, (project["id"], old_id)) is None


def _mcp(client, key, tool, args):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(result):
    assert result.get("isError") is not True, result
    return result["structuredContent"]


def test_a_console_allocated_prd_2_is_found_by_every_prd_tool(
        client, auth, db, monkeypatch):
    """GRPH-2674. The console's second id is the stored id ``PRD-2``, which the seeded
    core PRD already holds. A bare fetch refuses that guess. The display id and the
    stored id, asked through a key scoped to this project, both name this PRD.
    """
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Console Grill")
    _map(db, fake, project["id"], "cp_grill")
    _silence(client, auth, db, fake, {project["id"]})

    _create(client, auth, db, project["id"], "First allocation")
    second = _create(client, auth, db, project["id"], "Console memory")
    assert second.id == "PRD-2"
    display = second.key
    assert display != "PRD-2"
    db.expire_all()
    # Seeded core PRD-2 and this row. A bare get is not a choice between them.
    assert db.get(Prd, "PRD-2") is None
    held = db.get(Prd, (project["id"], "PRD-2"))
    assert held.title == "Console memory" and held.key == display

    scoped = client.post(
        "/api/api-keys", headers=auth,
        json={"name": "console-grill", "project_id": project["id"]},
    ).json()["plaintext"]
    # A key that can see both projects must still refuse the bare id.
    open_key = client.post(
        "/api/api-keys", headers=auth, json={"name": "sees-both"},
    ).json()["plaintext"]
    missed = _mcp(client, open_key, "get_prd", {"prd_id": "PRD-2"})
    assert missed["structuredContent"]["error"]["code"] == "not_found"

    title = "Console memory"
    for asked in (display, "PRD-2"):
        got = _ok(_mcp(client, scoped, "get_prd", {"prd_id": asked}))
        assert got["id"] == display and got["project_id"] == project["id"]
        assert got["title"] == title
        assert got["title"] != "Memory & Semantic Recall"

        title = f"Renamed via {asked}"
        updated = _ok(_mcp(client, scoped, "update_prd", {"prd_id": asked, "title": title}))
        assert updated["id"] == display and updated["title"] == title

        grilled = _ok(_mcp(client, scoped, "grill_prd", {"prd_id": asked}))
        assert grilled["prd_id"] == display and "?" in grilled["questions"]

        answered = _ok(_mcp(client, scoped, "answer_grill", {
            "prd_id": asked,
            "answer": f"The author said the scope stays on this box for {asked}.",
        }))
        assert answered["prd_id"] == display

        covered = _ok(_mcp(client, scoped, "prd_coverage", {"prd_id": asked}))
        assert covered["prd_id"] == display and covered["title"] == title

        acceptance = _ok(_mcp(client, scoped, "prd_acceptance", {
            "prd_id": asked, "view": "completeness"}))
        assert acceptance["prd_id"] == display and acceptance["view"] == "completeness"

        decomposed = _ok(decompose_mcp(client, scoped, {
            "prd_id": asked, "create": False}))
        assert decomposed.get("pending") is not True, decomposed
        assert decomposed["prd_id"] == display
        assert "prd not found" not in json.dumps(decomposed)

        rebasing = _mcp(client, scoped, "request_rebaseline", {
            "prd_id": asked, "reason_type": "learning",
            "reason": "the console id is the stored id",
        })
        refusal = rebasing["structuredContent"]["error"]
        assert refusal["code"] == "validation"
        assert "baseline" in refusal["message"]
        assert "prd not found" not in refusal["message"]

    # Last: a draft with no baseline is refused, and that refusal is the proof it was found.
    for asked in (display, "PRD-2"):
        closed = _mcp(client, scoped, "close_prd", {"prd_id": asked, "dispositions": []})
        err = (closed.get("structuredContent") or {}).get("error") or {}
        if closed.get("isError"):
            assert err.get("code") != "not_found", closed
            assert "prd not found" not in (err.get("message") or ""), closed
        else:
            assert closed["structuredContent"].get("mode")


def _seed_prds(db, project_id, numbers):
    """PRDs the box held before the console counter existed, with gaps like a real box."""
    for n in numbers:
        db.add(Prd(
            id=f"PRD-{n}", number=n, project_id=project_id, title=f"seeded {n}",
            status="draft", version="v0.1", body=f"body {n}", linked=[],
        ))
    db.commit()


def test_an_unseeded_console_counter_never_reuses_a_low_number(client, auth, db, monkeypatch):
    """GRPH-2673: the box holds PRDs up to 136, the console's counter starts at 1.

    The first answer (PRD-1) is held here; the second (PRD-2) is free but far below the
    floor — the incident's retry. Neither may be stored: each create mints provisionally
    above 136, and the console was asked both times (the answers were refused, not skipped).
    The console here predates GBC-630 and ignores the floor field; the box still sends it
    (GRPH-2682), and the second create's floor includes the first provisional number.
    """
    fake = _fake(monkeypatch)
    fake.specs.honour_floor = False
    _link(db)
    project = _project(client, auth, "Seeded Box")
    _map(db, fake, project["id"], "cp_seeded")
    _silence(client, auth, db, fake, {project["id"]})
    _seed_prds(db, project["id"], [1, 5, 136])

    first = _create(client, auth, db, project["id"], "After the link")
    second = _create(client, auth, db, project["id"], "The retry")
    assert first.number == 137 and second.number == 138
    assert first.spec_id_provisional is True and second.spec_id_provisional is True
    assert db.get(Prd, (project["id"], "PRD-2")) is None
    assert db.get(Prd, (project["id"], "PRD-1")).title == "seeded 1"
    ids_posts = [r for r in fake.requests if r["path"] == "/api/sync/specs/ids"]
    assert len(ids_posts) == 2
    assert fake.specs.id_bodies == [{"kind": "prd", "floor": 136},
                                    {"kind": "prd", "floor": 137}]


def test_a_console_answer_already_held_on_the_box_does_not_fail_create(
        client, auth, db, monkeypatch):
    """GRPH-2673: an allocated id that already exists is not a create_prd failure.
    The box mints provisionally and no existing PRD is touched. The console predates
    GBC-630 (ignores floor), so it can still answer an id the box holds."""
    fake = _fake(monkeypatch)
    fake.specs.honour_floor = False
    _link(db)
    project = _project(client, auth, "Held Answer")
    _map(db, fake, project["id"], "cp_held")
    _silence(client, auth, db, fake, {project["id"]})
    # PRD-9 at number 2 is the shape a claim rename leaves: the console id is ahead of
    # the number the box renders, so only the existence check can refuse that answer.
    db.add(Prd(id="PRD-9", number=2, project_id=project["id"], title="renamed 9",
               status="draft", version="v0.1", body="body 9", linked=[]))
    db.commit()
    _seed_prds(db, project["id"], [1])

    first = _create(client, auth, db, project["id"], "Clash on the first answer")
    assert first.id != "PRD-1" and first.number == 3
    assert first.spec_id_provisional is True

    monkeypatch.setattr(
        psc, "allocate_spec_id",
        lambda *a, **k: psc.SpecResult(status="ok", served=True, doc_id="PRD-9"))
    second = _create(client, auth, db, project["id"], "Clash above the floor")
    assert second.id != "PRD-9" and second.number == 4
    assert second.spec_id_provisional is True

    db.expire_all()
    held_one = db.get(Prd, (project["id"], "PRD-1"))
    assert held_one.title == "seeded 1" and held_one.body == "body 1"
    held_nine = db.get(Prd, (project["id"], "PRD-9"))
    assert held_nine.title == "renamed 9" and held_nine.number == 2
    assert held_one.spec_id_provisional is False and held_nine.spec_id_provisional is False


def test_a_console_answer_above_the_floor_is_still_taken(client, auth, db, monkeypatch):
    """The guard refuses low answers, not every answer: a caught-up console's id is
    stored as is and is not provisional."""
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Caught Up")
    _map(db, fake, project["id"], "cp_above")
    _silence(client, auth, db, fake, {project["id"]})
    _seed_prds(db, project["id"], [1, 5, 136])
    monkeypatch.setattr(
        psc, "allocate_spec_id",
        lambda *a, **k: psc.SpecResult(status="ok", served=True, doc_id="PRD-137"))
    made = _create(client, auth, db, project["id"], "Above the floor")
    assert made.id == "PRD-137" and made.number == 137
    assert made.spec_id_provisional is False


def test_claim_provisional_refuses_a_low_console_answer(client, auth, db, monkeypatch):
    """GRPH-2673 on the rename path: a provisional PRD is not renamed to a console id
    at or below the floor. It stays provisional until the answer is above it."""
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Claim Floor")
    _map(db, fake, project["id"], "cp_claim")
    _silence(client, auth, db, fake, {project["id"]})
    _seed_prds(db, project["id"], [1, 5, 136])
    monkeypatch.setattr(
        psc, "allocate_spec_id",
        lambda *a, **k: psc.SpecResult(status="unknown", reason="offline"))
    made = _create(client, auth, db, project["id"], "Offline draft")
    assert made.spec_id_provisional is True and made.number == 137
    provisional = made.id

    monkeypatch.setattr(
        psc, "allocate_spec_id",
        lambda *a, **k: psc.SpecResult(status="ok", served=True, doc_id="PRD-3"))
    assert spec_id_claims.claim_provisional(db, made) is None
    db.expire_all()
    row = db.get(Prd, (project["id"], provisional))
    assert row is not None and row.spec_id_provisional is True
    assert db.get(Prd, (project["id"], "PRD-3")) is None
    assert list(db.scalars(select(PrdRenumber))) == []

    monkeypatch.setattr(
        psc, "allocate_spec_id",
        lambda *a, **k: psc.SpecResult(status="ok", served=True, doc_id="PRD-200"))
    renamed = spec_id_claims.claim_provisional(db, row)
    db.expire_all()
    assert renamed is not None and renamed.id == "PRD-200"
    assert renamed.spec_id_provisional is False
    assert db.get(Prd, (project["id"], provisional)) is None
    notice = db.scalar(select(PrdRenumber).where(PrdRenumber.project_id == project["id"]))
    assert (notice.old_id, notice.new_id) == (provisional, "PRD-200")


def test_a_linked_box_sends_its_floor_and_stores_the_consoles_answer(
        client, auth, db, monkeypatch):
    """GRPH-2682: the box's highest PRD is a box-minted <TAG>-P136. The ids request carries
    floor 136, a console that honours it answers PRD-137, and that id is stored — not
    provisional."""
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Floor Box")
    _map(db, fake, project["id"], "cp_floor")
    _silence(client, auth, db, fake, {project["id"]})
    tag = db.get(Project, project["id"]).tag
    db.add(Prd(id=f"{tag}-P136", number=136, project_id=project["id"], title="seeded 136",
               status="draft", version="v0.1", body="body 136", linked=[]))
    db.commit()

    made = _create(client, auth, db, project["id"], "Above the seeded floor")
    assert made.id == "PRD-137" and made.number == 137
    assert made.spec_id_provisional is False
    assert fake.specs.id_bodies == [{"kind": "prd", "floor": 136}]


def test_a_provisional_prd_is_renamed_on_the_next_allocation(client, auth, db, monkeypatch):
    """GRPH-2682: the create happened offline; once the console honours floor, the next
    allocation answers above it and the provisional PRD is renamed to the console's id."""
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Claim Catchup")
    _map(db, fake, project["id"], "cp_catchup")
    _silence(client, auth, db, fake, {project["id"]})
    _seed_prds(db, project["id"], [1, 5, 136])
    real = psc.allocate_spec_id
    monkeypatch.setattr(
        psc, "allocate_spec_id",
        lambda *a, **k: psc.SpecResult(status="unknown", reason="offline"))
    made = _create(client, auth, db, project["id"], "Offline draft")
    assert made.spec_id_provisional is True and made.number == 137
    provisional = made.id

    monkeypatch.setattr(psc, "allocate_spec_id", real)
    renamed = spec_id_claims.claim_provisional(db, made)
    db.expire_all()
    assert renamed is not None and renamed.id == "PRD-137"
    assert renamed.number == 137 and renamed.spec_id_provisional is False
    assert db.get(Prd, (project["id"], provisional)) is None
    notice = db.scalar(select(PrdRenumber).where(PrdRenumber.project_id == project["id"]))
    assert (notice.old_id, notice.new_id) == (provisional, "PRD-137")
    # The floor sent leaves out the provisional's own number: the console catching up
    # to it is a rename to the same number, not a reuse of another PRD's.
    assert fake.specs.id_bodies == [{"kind": "prd", "floor": 136}]


def test_a_console_that_refuses_the_floor_still_mints_provisionally(
        client, auth, db, monkeypatch):
    """GRPH-2682: a console that rejects floor leaves GRPH-2673 in place — create succeeds
    provisionally above the floor and no seeded PRD is touched."""
    fake = _fake(monkeypatch)
    _link(db)
    project = _project(client, auth, "Floor Refused")
    _map(db, fake, project["id"], "cp_refuse")
    _silence(client, auth, db, fake, {project["id"]})
    _seed_prds(db, project["id"], [1, 5, 136])
    seen = {}

    def refuses(*a, **k):
        seen.update(k)
        return psc.SpecResult(status="refused", served=True,
                              reason="floor must be a non-negative integer", field="floor")

    monkeypatch.setattr(psc, "allocate_spec_id", refuses)
    made = _create(client, auth, db, project["id"], "Refused floor")
    assert made.spec_id_provisional is True and made.number == 137
    assert seen.get("floor") == 136
    db.expire_all()
    assert db.get(Prd, (project["id"], "PRD-1")).title == "seeded 1"
    assert db.get(Prd, (project["id"], "PRD-136")).title == "seeded 136"


def test_allocate_sends_floor_on_the_wire_and_omits_it_when_none(client, db, monkeypatch):
    """GBC-630 wire shape: floor rides the ids body when given, is absent when not, and a
    negative floor is refused naming floor. A floor below the counter does not lower it."""
    fake = _fake(monkeypatch)
    _link(db)
    fake.specs.reach("cp_wire", TOKEN)
    ok = psc.allocate_spec_id(db, project="cp_wire", kind="prd", floor=136)
    assert (ok.status, ok.doc_id) == ("ok", "PRD-137")
    assert fake.specs.id_bodies[-1] == {"kind": "prd", "floor": 136}
    bad = psc.allocate_spec_id(db, project="cp_wire", kind="prd", floor=-1)
    assert (bad.status, bad.field) == ("refused", "floor")
    plain = psc.allocate_spec_id(db, project="cp_wire", kind="prd")
    assert plain.doc_id == "PRD-138"
    assert fake.specs.id_bodies[-1] == {"kind": "prd"}
    low = psc.allocate_spec_id(db, project="cp_wire", kind="prd", floor=5)
    assert low.doc_id == "PRD-139"
