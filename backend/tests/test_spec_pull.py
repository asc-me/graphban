"""The box reads other deployments' specs and applies console revisions (GRPH-1677)."""
import pytest

from app.models import RemoteSpec
from app.services import code_sync, spec_pull
from app.services import prds as prd_svc

URL, KEY = "https://console.example", "k"
_real_link_status = code_sync.link_status


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise spec_pull.httpx.HTTPError("x")


@pytest.fixture()
def console(monkeypatch):
    state = {"record": {}, "reports": [], "config": {"features": ["specs"]}, "get": 200}

    def get(url, params=None, headers=None, timeout=None):
        if url.endswith("/api/config"):
            return _Resp(200, state["config"])
        if params["project"] != state.get("only", params["project"]):
            return _Resp(state["get"], {})
        return _Resp(state["get"], state["record"])

    def post(url, json=None, headers=None, timeout=None):
        state["reports"].append(json)
        return _Resp(200)

    monkeypatch.setattr(spec_pull.httpx, "get", get)
    monkeypatch.setattr(spec_pull.httpx, "post", post)
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": True})
    return state


def _prd(client, auth, name="Pull One"):
    p = client.post("/api/projects", headers=auth, json={"name": name}).json()
    prd = client.post("/api/prds", headers=auth, json={
        "title": "Mine", "project_id": p["id"], "template": "standard"}).json()
    return p, prd


def _pull(db):
    db.expire_all()
    return spec_pull.pull_specs(db, cloud_url=URL, api_key=KEY)


def test_remote_spec_is_stored_read_only_with_home(client, auth, db, console):
    p, _ = _prd(client, auth)
    console["only"] = "Pull One"
    console["record"] = {"specs": [{"prd_id": "OTHER-P1", "title": "Theirs", "home": "box-a",
                                    "base_hash": "h1", "body_markdown": "# T"}]}
    out = _pull(db)
    assert out["remote"] == ["OTHER-P1"]
    row = db.get(RemoteSpec, "OTHER-P1")
    assert row.home == "box-a" and row.base_hash == "h1"
    assert spec_pull.list_remote(db, p["id"])[0]["home"] == "box-a"
    assert prd_svc.get_prd(db, "OTHER-P1") is None  # never a Prd, so never editable
    with pytest.raises(spec_pull.RemoteSpecRefused, match="box-a"):
        spec_pull.refuse_if_remote(db, "OTHER-P1")
    r = client.post("/api/prds/OTHER-P1/decompose", headers=auth)
    assert r.status_code == 409 and "box-a" in r.text
    assert "spec.remote_is_read_only" in r.text  # the refusal names its rule
    console["record"] = {"specs": []}
    _pull(db)
    assert db.get(RemoteSpec, "OTHER-P1") is None


def test_matching_revision_applies_and_reports(client, auth, db, console):
    _, prd = _prd(client, auth)
    console["only"] = "Pull One"
    cur = prd_svc.body_hash(prd_svc.get_prd(db, prd["id"]).body)
    console["record"] = {"revisions": [{"id": 7, "prd_id": prd["id"], "base_hash": cur,
                                        "body_markdown": "# Mine\n\n## Overview\n\nnew\n",
                                        "author": "Dana"}]}
    out = _pull(db)
    assert out["applied"] == [prd["id"]]
    got = prd_svc.get_prd(db, prd["id"])
    assert "new" in got.body and got.version != "v0.1"
    rep = console["reports"][-1]["results"][0]
    assert rep["status"] == "applied" and rep["id"] == 7
    # re-served after a lost report: reads applied, not conflict
    assert _pull(db)["applied"] == [prd["id"]]


def test_stale_revision_is_conflict_and_not_applied(client, auth, db, console):
    _, prd = _prd(client, auth)
    console["only"] = "Pull One"
    before = prd_svc.get_prd(db, prd["id"]).body
    console["record"] = {"revisions": [{"id": 8, "prd_id": prd["id"], "base_hash": "stale",
                                        "body_markdown": "# overwritten", "author": "Dana"}]}
    out = _pull(db)
    assert out["conflicts"] == [prd["id"]] and out["applied"] == []
    assert prd_svc.get_prd(db, prd["id"]).body == before
    rep = console["reports"][-1]["results"][0]
    assert rep["status"] == "conflict" and rep["base_hash"] == prd_svc.body_hash(before)


def test_console_without_specs_is_untouched(db, console):
    console["config"] = {"features": []}
    assert _pull(db) is None
    console["config"] = {"features": ["specs"]}
    console["get"] = 404
    assert _pull(db) is None


# ---- GRPH-2530: a protocol 2 pull row (graphban-control docs/spec-sync-contract.md) ---------

def _protocol2_rows(db):
    """One PRD pushed by another box, then edited in the console, read back through the
    protocol 2 client from the contract fake — the row is the console's shape, not the box's."""
    from app.models import SyncLink
    from app.security import secrets
    from app.services import project_sync_client as psc
    from tests.project_sync_fake import FakeConsole

    other, me, project = "gb_dep_OTHER_BOX_TOKEN_2530", "gb_dep_THIS_BOX_TOKEN_2530", "cp_2530"
    fake = FakeConsole()
    fake.add_deployment(other, engineer="eng-a", label="box-a")
    fake.add_deployment(me, engineer="eng-b", label="box-b")
    fake.specs.reach(project, other, me)

    def link(token):
        row = db.get(SyncLink, "instance") or SyncLink(id="instance", console_url=URL,
                                                       cloud_url=URL)
        row.token_enc = secrets.encrypt(token)
        db.add(row)
        db.commit()

    link(other)
    body = "## Problem\nfirst\n"
    pushed = psc.push_spec(db, project=project, doc_id="OTHER-P2", title="Theirs", body=body,
                           base_hash=psc.derive_base_hash(body, None), parent_hash=None,
                           transport=fake.transport())
    assert pushed.stored is True
    served = fake.specs.console_edit(project, "OTHER-P2", body="## Problem\nedited\n")
    link(me)
    pulled = psc.pull_specs(db, project=project, transport=fake.transport())
    assert pulled.status == "ok"
    return pulled.specs, served


def test_protocol_2_pull_stores_the_console_served_hash_and_never_recomputes_it(
        client, auth, db, monkeypatch):
    p, _ = _prd(client, auth, name="Pull Two")
    rows, served = _protocol2_rows(db)
    assert "base_hash" not in rows[0]  # the contract's row: the version is under `latest`

    def recomputed(_body):
        raise AssertionError("the hash of a pulled version is the console's, never recomputed")

    monkeypatch.setattr(prd_svc, "body_hash", recomputed)
    from app.models import Project
    assert spec_pull._store_remote(db, db.get(Project, p["id"]), rows) == ["OTHER-P2"]
    monkeypatch.undo()
    row = db.get(RemoteSpec, "OTHER-P2")
    assert row.base_hash == served and served.startswith("cv_")
    # A hash the console assigned is not one the box could derive from the body.
    assert row.base_hash != prd_svc.body_hash(row.body)
    assert row.body == "## Problem\nedited\n" and row.title == "Theirs"
    assert row.home == "Cloud console"
    assert spec_pull.list_remote(db, p["id"])[0]["version"] == served


def test_a_pull_through_the_sync_path_stores_latest_base_hash(client, auth, db, console):
    _prd(client, auth)
    rows, served = _protocol2_rows(db)
    console["only"] = "Pull One"
    console["record"] = {"project": "cp_2530", "protocol": 2, "specs": rows, "revisions": []}
    assert _pull(db)["remote"] == ["OTHER-P2"]
    assert db.get(RemoteSpec, "OTHER-P2").base_hash == served


# ---- GRPH-2542: intent and strategy against the contract fake ----------------------------

def test_singleton_push_needs_a_note_and_a_clash_asks_a_person(db):
    from app.db import SessionLocal  # noqa: F401
    from app.models import SyncLink
    from app.security import secrets
    from app.services import project_sync_client as psc
    from tests.project_sync_fake import FakeConsole

    tok, proj = "gb_dep_T_2542", "cp_2542"
    fake = FakeConsole()
    fake.add_deployment(tok, engineer="eng", label="E")
    fake.specs.reach(proj, tok)
    row = SyncLink(id="instance", console_url=URL, cloud_url=URL)
    row.token_enc = secrets.encrypt(tok)
    db.add(row)
    db.commit()
    t = fake.transport()

    def push(body, parent, note=None):
        return spec_pull.push_singleton(
            db, project=proj, kind="intent", body=body, parent_hash=parent, note=note,
            base_hash=psc.derive_base_hash(body, parent), transport=t)

    first = push("why", None)
    assert first["status"] == "ok" and first["doc_id"] == "INTENT"
    n = len(fake.specs.bodies)
    for blank in (None, "", "   "):
        with pytest.raises(spec_pull.NoteRequired):
            push("why now", first["base_hash"], blank)
    assert len(fake.specs.bodies) == n  # nothing was sent
    assert push("why now", first["base_hash"], "sharper")["status"] == "ok"
    clash = push("other", None)
    assert clash == {"status": "needs_person", "reason": "singleton_exists", "doc_id": "INTENT"}


def test_no_singleton_row_is_not_written_not_empty():
    rows = [{"doc_id": "INTENT", "latest": {"base_hash": "h", "body": ""}}]
    assert spec_pull.singleton_text(rows, "intent") == ""
    assert spec_pull.singleton_text(rows, "strategy") is None


def test_intent_and_strategy_are_keyed_by_kind_and_never_allocated(db):
    """GRPH-2541: a singleton kind asks the console for no id and is never renumbered."""
    def refuse(*a, **k):
        raise AssertionError("an id was requested for a singleton kind")

    from app.services import project_sync_client as client

    orig = client.allocate_spec_id
    client.allocate_spec_id = refuse
    try:
        assert spec_pull.spec_doc_id(db, project="P", kind="intent") == "INTENT"
        assert spec_pull.spec_doc_id(db, project="P", kind="strategy") == "STRATEGY"
    finally:
        client.allocate_spec_id = orig
    assert spec_pull.stored_doc_id("intent", "INTENT-2") == "INTENT"
    assert spec_pull.stored_doc_id("strategy", "X-9") == "STRATEGY"
    assert spec_pull.stored_doc_id("prd", "P-7") == "P-7"


# ---- GRPH-2531: the protocol marker on every spec call, and pull-replace -----------------

_TOKEN_2531 = "gb_sync_PINNED_KEY_2531"


def _p2_console(client, auth, db, monkeypatch, *, name="Marker One"):
    """A protocol 2 contract fake serving specs, the box's sync path routed through it, and
    one local project mapped to console project `cp_2531` holding one PRD."""
    from app.models import SyncProject
    from tests.project_sync_fake import FakeConsole

    fake = FakeConsole()
    fake.features["specs"] = True
    fake.add_deployment(_TOKEN_2531, engineer="eng-m", label="box-m")
    fake.specs.reach("cp_2531", _TOKEN_2531)
    fake.install(monkeypatch)
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": True})
    p, prd = _prd(client, auth, name=name)
    db.add(SyncProject(local_project_id=p["id"], cloud_project_id="cp_2531"))
    db.commit()
    # The seeded projects publish nothing. Each is mapped to a console project of its own:
    # a POST names its project in X-Cloud-Project (contract section 3), so the held report
    # of an unmapped project could not say which project it is for.
    for other in client.get("/api/projects", headers=auth).json():
        if other["id"] != p["id"]:
            client.put(f"/api/projects/{other['id']}/publish-to-org", headers=auth,
                       json={"specs": False})
            db.add(SyncProject(local_project_id=other["id"],
                               cloud_project_id=f"cp_seed_{other['id']}"))
            fake.specs.reach(f"cp_seed_{other['id']}", _TOKEN_2531)
    db.commit()
    return fake, p, prd


def _publish(db):
    from app.services import spec_publish

    db.expire_all()
    return spec_publish.publish_specs(db, cloud_url=URL, api_key=_TOKEN_2531)


def _pull2(db):
    db.expire_all()
    return spec_pull.pull_specs(db, cloud_url=URL, api_key=_TOKEN_2531)


def _edit_locally(db, prd_id, text):
    from app.models import Prd

    db.expire_all()
    row = db.get(Prd, prd_id)
    row.body = (row.body or "") + text
    db.commit()
    return row.body


def test_every_spec_call_carries_the_marker_and_the_fake_refuses_one_without_it(
        client, auth, db, monkeypatch):
    from app.models import SpecPublish

    fake, _, prd = _p2_console(client, auth, db, monkeypatch)
    fake.specs.require_marker = True
    assert _publish(db)["published"] == [prd["id"]]
    pulled = _pull2(db)
    assert "failed" not in pulled and pulled["remote"] == []
    spec_calls = [r for r in fake.requests if r["path"].startswith("/api/sync/specs")]
    assert {r["method"] for r in spec_calls} == {"GET", "POST"}
    assert all(r["headers"].get("x-spec-protocol") == "2" for r in spec_calls)
    assert fake.specs.refusals == []
    # The console answered with the marker, so the version it stored is the one held.
    row = db.get(SpecPublish, prd["id"])
    assert row.held_hash and fake.specs.spec("cp_2531", prd["id"]).latest.base_hash == row.held_hash

    # The fake refuses a spec call without the marker: it is not a lenient double.
    import httpx
    bare = httpx.get(f"{URL}/api/sync/specs", params={"project": "cp_2531"},
                     headers={"X-API-Key": _TOKEN_2531})
    assert bare.status_code == 400 and bare.json()["detail"] == "spec_protocol_required"


def test_a_newer_console_version_replaces_the_local_copy_with_no_unpushed_change(
        client, auth, db, monkeypatch):
    from app.models import Prd, SpecPublish

    fake, _, prd = _p2_console(client, auth, db, monkeypatch)
    _publish(db)
    served = fake.specs.console_edit("cp_2531", prd["id"], body="## Problem\nconsole text\n")
    out = _pull2(db)
    assert out["replaced"] == [prd["id"]] and "pending_push" not in out
    db.expire_all()
    got = db.get(Prd, prd["id"])
    assert got.body == "## Problem\nconsole text\n"
    row = db.get(SpecPublish, prd["id"])
    assert row.held_hash == served  # the console's hash, never recomputed
    assert row.base_hash == prd_svc.body_hash(got.body)
    # Nothing to push back: the pulled version is not an unpushed change.
    pushes = len(fake.specs.bodies)
    assert _publish(db)["published"] == []
    assert len(fake.specs.bodies) == pushes
    # A pull with nothing newer replaces nothing.
    assert "replaced" not in _pull2(db)
    # The next local edit is pushed on top of the console's version, and lands.
    _edit_locally(db, prd["id"], "\nbox addition\n")
    assert _publish(db)["published"] == [prd["id"]]
    latest = fake.specs.spec("cp_2531", prd["id"]).latest
    assert latest.parent_hash == served and "box addition" in latest.body
    assert db.get(SpecPublish, prd["id"]).held_hash == latest.base_hash


def test_an_unpushed_local_change_is_never_replaced_by_the_console(
        client, auth, db, monkeypatch):
    from app.models import Prd

    fake, _, prd = _p2_console(client, auth, db, monkeypatch)
    _publish(db)
    fake.specs.console_edit("cp_2531", prd["id"], body="## Problem\nconsole text\n")
    mine = _edit_locally(db, prd["id"], "\nlocal, not yet pushed\n")
    out = _pull2(db)
    assert out["pending_push"] == [prd["id"]] and "replaced" not in out
    db.expire_all()
    assert db.get(Prd, prd["id"]).body == mine
    # The push made from the older version is refused by the console (section 6 is the
    # retry); the local change is still not overwritten by the next pull.
    pub = _publish(db)
    assert pub["published"] == [] and pub["failed"][0]["status"] == 409
    assert _pull2(db)["pending_push"] == [prd["id"]]
    db.expire_all()
    assert db.get(Prd, prd["id"]).body == mine


def test_unlink_keeps_the_last_copy_and_the_box_is_the_reference_again(
        client, auth, db, console, monkeypatch):
    p, mine = _prd(client, auth, name="Unlink Keep")
    console["only"] = "Unlink Keep"
    console["record"] = {"specs": [{"prd_id": "OTHER-P7", "title": "Theirs", "home": "box-a",
                                    "base_hash": "h1", "body_markdown": "# Theirs\nbody"}]}
    _pull(db)
    assert db.get(RemoteSpec, "OTHER-P7") is not None
    db.add(RemoteSpec(prd_id="INTENT", project_id=p["id"], title="Intent", body="# why"))
    db.commit()
    monkeypatch.setattr(code_sync, "is_box_admin", lambda _db, _u: True)
    monkeypatch.setattr(code_sync, "link_status", _real_link_status)

    r = client.delete("/api/sync/link", headers=auth)
    assert r.status_code == 200, r.text

    db.expire_all()
    assert db.get(RemoteSpec, "OTHER-P7") is None
    kept = prd_svc.get_prd(db, "OTHER-P7")
    assert kept is not None and kept.title == "Theirs" and kept.body == "# Theirs\nbody"
    assert kept.project_id == p["id"]
    # Editable locally (no remote-spec refusal) and new PRDs are numbered locally.
    spec_pull.refuse_if_remote(db, "OTHER-P7")
    assert client.patch("/api/prds/OTHER-P7", headers=auth,
                        json={"title": "Edited"}).status_code == 200
    new = client.post("/api/prds", headers=auth, json={
        "title": "Next", "project_id": p["id"], "template": "standard"}).json()
    assert new["id"] not in {mine["id"], "OTHER-P7"}
    # Intent and strategy are not PRDs and are not made into them.
    assert prd_svc.get_prd(db, "INTENT") is None
    # A second unlink changes nothing.
    assert client.delete("/api/sync/link", headers=auth).status_code == 200


def test_a_board_is_read_only_and_replaced_only_when_the_served_hash_differs():
    with pytest.raises(spec_pull.BoardReadOnly):
        spec_pull.refuse_board_edit("board", "BOARD-1")
    spec_pull.refuse_board_edit("prd", "PRD-1")
    row = {"doc_id": "BOARD-1", "latest": {"base_hash": "h2", "body": "kind: board\n"}}
    assert spec_pull.board_replaced("h1", row) is True
    assert spec_pull.board_replaced("h2", row) is False
    assert spec_pull.board_replaced(None, row) is True


# ---- GRPH-2532: the first sync holds every spec, the held report, absent specs, protocol 1 --

_OTHER_2532 = "gb_dep_OTHER_BOX_TOKEN_2532"
_BOARD_2532 = "kind: board\nid: BOARD-1\ntitle: Roadmap\nstate: open\n"


def _other_box(fake, *projects):
    fake.add_deployment(_OTHER_2532, engineer="eng-o", label="box-o")
    for project in ("cp_2531", *projects):
        fake.specs.reach(project, _OTHER_2532)


def _other_push(doc_id, body, *, kind="prd", title="Theirs", project="cp_2531"):
    """Another box pushes a first version straight at the console (a protocol 2 wire call)."""
    import httpx
    from app.services import project_sync_client as psc

    base = psc.derive_base_hash(body, None)
    r = httpx.post(f"{URL}/api/sync/specs", headers={
        "X-API-Key": _OTHER_2532, "X-Spec-Protocol": "2", "X-Cloud-Project": project}, json={
        "doc_id": doc_id, "kind": kind, "format": psc.SPEC_KINDS[kind], "base_hash": base,
        "parent_hash": None, "title": title, "body": body})
    assert r.status_code == 200 and r.json()["stored"] is True, r.text
    return base


def _sync(db):
    """One sync, in the order `code_sync._sync_tail` runs it: publish, then pull."""
    return _publish(db), _pull2(db)


def _held_posts(fake, project="cp_2531"):
    return [r for r in fake.requests if r["path"] == "/api/sync/specs/held"
            and r["headers"].get("x-cloud-project") == project]


def _report(fake, project="cp_2531"):
    got = fake.specs.held_report(project, _TOKEN_2531)
    return None if got is None else {r["doc_id"]: r["base_hash"] for r in got}


def test_a_new_box_holds_every_spec_of_the_project_after_its_first_sync(
        client, auth, db, monkeypatch):
    from app.models import SpecPublish

    fake, p, prd = _p2_console(client, auth, db, monkeypatch)
    fake.specs.require_marker = True
    _other_box(fake)
    hashes = {
        "OTHER-P1": _other_push("OTHER-P1", "## Problem\none\n"),
        "OTHER-P2": _other_push("OTHER-P2", "## Problem\ntwo\n"),
        "INTENT": _other_push("INTENT", "# Why\n", kind="intent", title="Intent"),
        "STRATEGY": _other_push("STRATEGY", "# How\n", kind="strategy", title="Strategy"),
        "BOARD-1": _other_push("BOARD-1", _BOARD_2532, kind="board", title="Roadmap"),
    }
    # A version written in the console carries a hash the box could not derive.
    hashes["OTHER-P2"] = fake.specs.console_edit("cp_2531", "OTHER-P2",
                                                 body="## Problem\nedited\n")
    assert _report(fake) is None  # never reported: unavailable, not up to date

    _, pulled = _sync(db)
    assert "failed" not in pulled and fake.specs.refusals == []
    assert pulled["remote"] == sorted(hashes)
    rows = db.query(RemoteSpec).filter_by(project_id=p["id"]).all()
    # Intent, strategy and boards are stored under the project's own key (GRPH-2540) ...
    assert {r.prd_id for r in rows} == {
        "OTHER-P1", "OTHER-P2", *(f"{p['id']}:{d}" for d in ("INTENT", "STRATEGY", "BOARD-1"))}
    # ... and are held, listed and reported under the id the console serves.
    held = {spec_pull.doc_id_of(r): r for r in rows}
    assert {k: r.base_hash for k, r in held.items()} == hashes
    assert [r["id"] for r in spec_pull.list_remote(db, p["id"])] == sorted(hashes)
    assert held["OTHER-P2"].body == "## Problem\nedited\n"
    assert held["BOARD-1"].body == _BOARD_2532 and held["INTENT"].body == "# Why\n"
    assert all(r.not_on_console_at is None for r in held.values())
    assert all(r["on_console"] is True for r in spec_pull.list_remote(db, p["id"]))
    # The box reported every version it holds, its own PRD included, with the console's hashes.
    mine = db.get(SpecPublish, prd["id"]).held_hash
    assert mine and _report(fake) == {**hashes, prd["id"]: mine}
    assert {"project": "Marker One", "specs": 6} in pulled["held_reported"]
    assert "not_on_console" not in pulled


def test_an_intent_held_in_two_linked_projects_is_reported_as_INTENT_and_marked_per_project(
        client, auth, db, monkeypatch):
    """Every project has an `INTENT`. The console knows it by that id, never by the box's
    `<project id>:INTENT` row key, and a purge in one project marks that project's copy only."""
    from app.models import SpecPublish, SyncProject

    fake, p, prd = _p2_console(client, auth, db, monkeypatch)
    second = db.query(SyncProject).filter(SyncProject.local_project_id != p["id"]).first()
    p2, cp2 = second.local_project_id, second.cloud_project_id
    _other_box(fake, cp2)
    one = _other_push("INTENT", "# Why one\n", kind="intent", title="Intent")
    two = _other_push("INTENT", "# Why two\n", kind="intent", title="Intent", project=cp2)

    _, pulled = _sync(db)
    assert "failed" not in pulled and fake.specs.refusals == []
    assert db.get(RemoteSpec, f"{p['id']}:INTENT").base_hash == one
    assert db.get(RemoteSpec, f"{p2}:INTENT").base_hash == two
    # Reported as `INTENT` in each project: a project-scoped id is one the console refuses.
    mine = db.get(SpecPublish, prd["id"]).held_hash
    assert _report(fake) == {"INTENT": one, prd["id"]: mine}
    assert _report(fake, cp2) == {"INTENT": two}
    assert spec_pull.held_specs(db, p2) == [{"doc_id": "INTENT", "base_hash": two}]
    assert spec_pull.project_direction(db, p["id"])["intent"] == "# Why one\n"

    # Purged in the first project's console only.
    fake.specs.console_purge("cp_2531", "INTENT")
    _, pulled = _sync(db)
    assert "failed" not in pulled and fake.specs.refusals == []
    assert pulled["not_on_console"] == ["INTENT"]  # once: the second project's is still served
    assert spec_pull.not_on_console(db, p["id"]) == ["INTENT"]
    assert spec_pull.not_on_console(db, p2) == []
    kept = db.get(RemoteSpec, f"{p['id']}:INTENT")
    assert kept.body == "# Why one\n" and kept.not_on_console_at is not None
    assert db.get(RemoteSpec, f"{p2}:INTENT").not_on_console_at is None
    assert [(r["id"], r["on_console"]) for r in spec_pull.list_remote(db, p["id"])] == [
        ("INTENT", False)]
    assert [(r["id"], r["on_console"]) for r in spec_pull.list_remote(db, p2)] == [
        ("INTENT", True)]
    # The marked copy leaves the first project's report; the second project's did not move.
    assert _report(fake) == {prd["id"]: mine}
    assert _report(fake, cp2) == {"INTENT": two} and len(_held_posts(fake, cp2)) == 1
    # The console is the reference: a purged intent is not the project's intent any more.
    assert spec_pull.project_direction(db, p["id"])["intent"] is None
    assert spec_pull.project_direction(db, p2)["intent"] == "# Why two\n"

    # Written again in the console: served, so unmarked, held and reported again.
    again = _other_push("INTENT", "# Why again\n", kind="intent", title="Intent")
    _, pulled = _sync(db)
    assert "not_on_console" not in pulled and "failed" not in pulled
    assert db.get(RemoteSpec, f"{p['id']}:INTENT").not_on_console_at is None
    assert _report(fake) == {"INTENT": again, prd["id"]: mine}
    assert spec_pull.project_direction(db, p["id"])["intent"] == "# Why again\n"


def test_a_row_the_box_no_longer_holds_under_its_key_is_dropped_not_marked(client, auth, db):
    """Protocol 2 marks a copy the console stopped listing. A row the console did list but the
    box does not store, and one left under the bare id of a per-project spec, is not that."""
    from app.models import Project

    p, prd = _prd(client, auth, name="Stale Keys")
    project = db.get(Project, p["id"])
    for key in ("INTENT", "OTHER-P7", "OTHER-P8", prd["id"]):
        db.add(RemoteSpec(prd_id=key, project_id=p["id"], title=key, body="old", base_hash="h"))
    db.commit()

    stored = spec_pull._store_remote(db, project, [
        {"doc_id": "INTENT", "kind": "intent", "title": "Intent", "body_markdown": "# Why\n"},
        {"doc_id": "OTHER-P7", "kind": "runbook", "title": "Not a kind the box stores"},
        {"doc_id": prd["id"], "kind": "prd", "title": "The box's own PRD"},
    ], protocol_2=True)

    assert stored == ["INTENT"]
    rows = {r.prd_id: r.not_on_console_at for r in db.query(RemoteSpec).filter_by(
        project_id=p["id"])}
    # Only the copy the console no longer lists at all is kept and marked.
    assert set(rows) == {f"{p['id']}:INTENT", "OTHER-P8"}
    assert rows[f"{p['id']}:INTENT"] is None and rows["OTHER-P8"] is not None
    assert spec_pull.not_on_console(db, p["id"]) == ["OTHER-P8"]


def test_the_held_report_is_sent_whole_after_every_sync_that_changed_what_the_box_holds(
        client, auth, db, monkeypatch):
    from app.models import SpecPublish

    fake, _, prd = _p2_console(client, auth, db, monkeypatch)
    _other_box(fake)
    one = _other_push("OTHER-P1", "## Problem\none\n")
    _sync(db)
    first = db.get(SpecPublish, prd["id"]).held_hash
    assert _report(fake) == {"OTHER-P1": one, prd["id"]: first}
    assert len(_held_posts(fake)) == 1

    # A sync that changed nothing reports nothing.
    _, pulled = _sync(db)
    assert "held_reported" not in pulled and len(_held_posts(fake)) == 1

    # A pull that replaced a version: the whole report again, not only the row that moved.
    edited = fake.specs.console_edit("cp_2531", "OTHER-P1", body="## Problem\nedited\n")
    _, pulled = _sync(db)
    assert pulled["held_reported"] == [{"project": "Marker One", "specs": 2}]
    assert _report(fake) == {"OTHER-P1": edited, prd["id"]: first}

    # A push changes what the box holds too, though the pull that follows replaces nothing.
    _edit_locally(db, prd["id"], "\nbox addition\n")
    published, pulled = _sync(db)
    assert published["published"] == [prd["id"]] and "replaced" not in pulled
    second = db.get(SpecPublish, prd["id"]).held_hash
    assert second != first and _report(fake) == {"OTHER-P1": edited, prd["id"]: second}
    assert len(_held_posts(fake)) == 3


def test_a_held_report_the_console_did_not_take_is_sent_again_on_the_next_sync(
        client, auth, db, monkeypatch):
    import httpx

    fake, _, prd = _p2_console(client, auth, db, monkeypatch)
    routed = httpx.post

    def post(url, **kwargs):
        if url.endswith("/api/sync/specs/held") and outage["on"]:
            raise httpx.ConnectError("console unreachable")
        return routed(url, **kwargs)

    outage = {"on": True}
    monkeypatch.setattr(httpx, "post", post)
    _, pulled = _sync(db)
    assert {"project": "Marker One", "op": "held", "error": "ConnectError"} in pulled["failed"]
    assert "held_reported" not in pulled and _report(fake) is None

    outage["on"] = False
    _, pulled = _sync(db)  # nothing about what the box holds moved; the report is still owed
    assert "failed" not in pulled
    assert {"project": "Marker One", "specs": 1} in pulled["held_reported"]
    assert list(_report(fake)) == [prd["id"]]


def test_a_spec_absent_from_the_pull_is_kept_marked_and_not_pushed_again(
        client, auth, db, monkeypatch):
    from app.models import Prd, SpecPublish

    fake, p, prd = _p2_console(client, auth, db, monkeypatch)
    _other_box(fake)
    kept = _other_push("OTHER-P1", "## Problem\none\n")
    two = _other_push("OTHER-P2", "## Problem\ntwo\n")
    _sync(db)
    mine_body = db.get(Prd, prd["id"]).body

    # An owner deletes two specs in the console: one this box pulled, one it pushed.
    console = fake.specs._project("cp_2531").specs
    purged = {doc_id: console[doc_id] for doc_id in ("OTHER-P1", prd["id"])}
    fake.specs.console_purge("cp_2531", "OTHER-P1")
    fake.specs.console_purge("cp_2531", prd["id"])
    _, pulled = _sync(db)
    assert pulled["not_on_console"] == sorted(["OTHER-P1", prd["id"]])
    assert "failed" not in pulled and fake.specs.refusals == []
    db.expire_all()
    # Kept: the pulled copy with the body and hash it had, and the box's own PRD untouched.
    gone = db.get(RemoteSpec, "OTHER-P1")
    assert gone is not None and gone.base_hash == kept and gone.body == "## Problem\none\n"
    assert gone.not_on_console_at is not None
    assert db.get(Prd, prd["id"]).body == mine_body
    assert db.get(SpecPublish, prd["id"]).not_on_console_at is not None
    assert db.get(RemoteSpec, "OTHER-P2").not_on_console_at is None
    assert spec_pull.not_on_console(db, p["id"]) == sorted(["OTHER-P1", prd["id"]])
    shown = {r["id"]: r["on_console"] for r in spec_pull.list_remote(db, p["id"])}
    assert shown == {"OTHER-P1": False, "OTHER-P2": True}
    # The report names only what the console still holds; it refuses any other id (422).
    assert _report(fake) == {"OTHER-P2": two}

    # Not pushed again by itself: neither as it is, nor after a local edit.
    pushes = len(fake.specs.bodies)
    _edit_locally(db, prd["id"], "\nedited after the purge\n")
    published, pulled = _sync(db)
    assert published["published"] == [] and published["not_on_console"] == [prd["id"]]
    assert "failed" not in published
    assert len(fake.specs.bodies) == pushes and fake.specs.spec("cp_2531", prd["id"]) is None
    assert not [r for r in fake.requests if r["method"] == "DELETE"]
    # The mark is reported on every sync, not only the one that made it.
    assert pulled["not_on_console"] == sorted(["OTHER-P1", prd["id"]])
    assert "edited after the purge" in db.get(Prd, prd["id"]).body

    # A pull that serves a marked spec again takes the mark off (the console restored it, or
    # the answer that left it out was wrong), and the edit held back since is pushed.
    console.update(purged)
    published, pulled = _sync(db)
    assert published["not_on_console"] == [prd["id"]]  # the mark was still on at publish
    assert "not_on_console" not in pulled and spec_pull.not_on_console(db, p["id"]) == []
    db.expire_all()
    assert db.get(RemoteSpec, "OTHER-P1").not_on_console_at is None
    assert db.get(SpecPublish, prd["id"]).not_on_console_at is None
    assert "failed" not in pulled
    assert set(_report(fake)) == {"OTHER-P1", "OTHER-P2", prd["id"]}
    assert _sync(db)[0]["published"] == [prd["id"]]
    assert "edited after the purge" in fake.specs.spec("cp_2531", prd["id"]).latest.body


def test_a_marked_spec_is_never_purged_and_its_mark_outlives_the_publish_flag(
        client, auth, db, monkeypatch):
    from app.models import Prd, SpecPublish

    fake, p, prd = _p2_console(client, auth, db, monkeypatch)
    _sync(db)
    fake.specs.console_purge("cp_2531", prd["id"])
    _sync(db)
    assert db.get(SpecPublish, prd["id"]).not_on_console_at is not None

    # The project stops publishing: the console holds nothing to delete, so nothing is asked.
    client.put(f"/api/projects/{p['id']}/publish-to-org", headers=auth, json={"specs": False})
    published, _ = _sync(db)
    assert published == {"published": [], "purged": []}
    assert not [r for r in fake.requests if r["method"] == "DELETE"]
    # Turning publishing back on is not a person asking for the purged spec to be pushed.
    client.put(f"/api/projects/{p['id']}/publish-to-org", headers=auth, json={"specs": True})
    _edit_locally(db, prd["id"], "\nedited\n")
    published, pulled = _sync(db)
    assert published["published"] == [] and published["not_on_console"] == [prd["id"]]
    assert pulled["not_on_console"] == [prd["id"]]
    assert fake.specs.spec("cp_2531", prd["id"]) is None

    # The PRD is deleted here: the record goes with it, still without a call to the console.
    db.expire_all()
    db.delete(db.get(Prd, prd["id"]))
    db.commit()
    published, pulled = _sync(db)
    assert published == {"published": [], "purged": []} and "not_on_console" not in pulled
    assert db.get(SpecPublish, prd["id"]) is None
    assert not [r for r in fake.requests if r["method"] == "DELETE"]


def test_a_prd_the_box_never_pushed_is_not_read_as_purged(client, auth, db, monkeypatch):
    from app.models import SpecPublish

    fake, p, prd = _p2_console(client, auth, db, monkeypatch)
    client.put(f"/api/projects/{p['id']}/publish-to-org", headers=auth, json={"specs": False})
    published, pulled = _sync(db)
    assert published["published"] == [] and db.get(SpecPublish, prd["id"]) is None
    assert "not_on_console" not in pulled and spec_pull.not_on_console(db, p["id"]) == []
    # Publishing turned on: it is pushed as a new spec, not held back as purged.
    client.put(f"/api/projects/{p['id']}/publish-to-org", headers=auth, json={"specs": True})
    assert _sync(db)[0]["published"] == [prd["id"]]
    assert fake.specs.spec("cp_2531", prd["id"]) is not None


def test_a_console_without_the_marker_gets_protocol_1_and_none_of_the_new_fields(
        client, auth, db, monkeypatch):
    import httpx

    from app.models import Project, SpecPublish

    fake, p, prd = _p2_console(client, auth, db, monkeypatch)
    fake.specs.served = False  # a console that predates the contract: it marks no answer
    _other_box(fake)

    def other_p1_push(doc_id, body):
        r = httpx.post(f"{URL}/api/sync/specs", headers={
            "X-API-Key": _OTHER_2532, "X-Cloud-Project": "cp_2531"}, json={
            "prd_id": doc_id, "title": "Theirs", "base_hash": prd_svc.body_hash(body),
            "body_markdown": body})
        assert r.status_code == 200, r.text

    other_p1_push("OTHER-P1", "## Problem\none\n")
    sent: list[dict] = []
    routed = httpx.post

    def post(url, **kwargs):
        if kwargs.get("headers", {}).get("X-API-Key") == _TOKEN_2531:
            sent.append({"url": url, "json": kwargs.get("json")})
        return routed(url, **kwargs)

    monkeypatch.setattr(httpx, "post", post)
    published, pulled = _sync(db)
    assert published["published"] == [prd["id"]] and pulled["remote"] == ["OTHER-P1"]
    _edit_locally(db, prd["id"], "\nsecond version\n")
    assert _sync(db)[0]["published"] == [prd["id"]]

    # None of the new fields went on the wire, and no protocol 2 route was called.
    assert [c["url"] for c in sent] == [f"{URL}/api/sync/specs"] * 2
    for call in sent:
        assert set(call["json"]) <= {"project", "prd_id", "title", "status", "body_markdown",
                                     "base_hash", "grill", "items", "version"}
        assert call["json"]["base_hash"] == prd_svc.body_hash(call["json"]["body_markdown"])
    assert {r["path"] for r in fake.requests} <= {"/api/config", "/api/sync/specs"}
    assert "held_reported" not in pulled and _report(fake) is None
    db.expire_all()
    assert db.get(SpecPublish, prd["id"]).held_hash == ""
    assert db.get(Project, p["id"]).spec_held_digest == ""

    # Protocol 1 keeps its own rule for a spec the console stops serving: it is dropped,
    # not kept and marked, and the box's own PRD is never read as purged.
    fake.specs.console_purge("cp_2531", "OTHER-P1")
    fake.specs.console_purge("cp_2531", prd["id"])
    _, pulled = _sync(db)
    assert db.get(RemoteSpec, "OTHER-P1") is None
    assert "not_on_console" not in pulled and "held_reported" not in pulled
    assert db.get(SpecPublish, prd["id"]).not_on_console_at is None
    assert not _held_posts(fake)


@pytest.mark.parametrize("missing", ["protocol in the body", "the marker"])
def test_a_pull_is_protocol_2_only_with_the_marker_and_protocol_2_in_the_body(
        client, auth, db, monkeypatch, missing):
    """Contract section 2: the marker AND `protocol: 2` in the pull body. An answer with only
    one of them lists what an older console lists, so nothing absent from it may be read as
    purged, and the box sends that console no held report."""
    import json as jsonlib

    from app.models import SpecPublish

    fake, p, prd = _p2_console(client, auth, db, monkeypatch)
    _sync(db)
    served = fake.specs._pull

    def half_marked(request, token, sp):
        body = jsonlib.loads(served(request, token, sp).content)
        body["specs"] = []
        if missing == "the marker":
            return fake._respond(200, json=body)
        body.pop("protocol")
        return fake._respond(200, json=body, headers={"X-Spec-Protocol": "2"})

    monkeypatch.setattr(fake.specs, "_pull", half_marked)
    posts = len(_held_posts(fake))
    _, pulled = _sync(db)
    assert "not_on_console" not in pulled and "held_reported" not in pulled
    assert "failed" not in pulled
    assert db.get(SpecPublish, prd["id"]).not_on_console_at is None
    assert len(_held_posts(fake)) == posts


def test_a_relinked_box_pushes_on_the_consoles_version_and_is_not_renumbered(
        client, auth, db, monkeypatch):
    """Contract section 11. Unlink keeps the id and the console's protocol-2 version.
    A relink pushes on that hash, so the console accepts it and does not renumber it.
    A spec the box holds no console version of goes out with no parent and can be renumbered.

    The held hash has to be one the console assigned. After a pull it is ``cv_…``, and
    ``SpecPublish.base_hash`` is the protocol-1 hash of the body. Pushing the body hash
    is ``unknown_parent``."""
    import json

    from app.models import Prd, SpecPublish, SyncProject
    from app.services import project_sync_lifecycle as lifecycle

    fake, p, prd = _p2_console(client, auth, db, monkeypatch, name="Relink Hold")
    assert _publish(db)["published"] == [prd["id"]]
    served = fake.specs.console_edit(
        "cp_2531", prd["id"], body="## Problem\nconsole text\n")
    assert _pull2(db)["replaced"] == [prd["id"]]
    db.expire_all()
    body_hash = prd_svc.body_hash(db.get(Prd, prd["id"]).body)
    assert served.startswith("cv_") and served != body_hash
    assert lifecycle.held_parent_hash(db, prd["id"]) == served
    assert db.get(SpecPublish, prd["id"]).base_hash == body_hash

    monkeypatch.setattr(code_sync, "link_status", _real_link_status)
    monkeypatch.setattr(code_sync, "is_box_admin", lambda _db, _u: True)
    assert client.delete("/api/sync/link", headers=auth).status_code == 200

    db.expire_all()
    assert prd_svc.get_prd(db, prd["id"]) is not None  # the id was not re-allocated
    assert lifecycle.held_parent_hash(db, prd["id"]) == served
    sent = len(fake.specs.bodies)
    quiet = _publish(db)
    assert quiet["reason"] == "not linked" and quiet["published"] == []
    assert len(fake.specs.bodies) == sent  # nothing is pushed while unlinked

    code_sync.set_link(db, cloud_url=URL, api_key=_TOKEN_2531, org="Acme")
    db.add(SyncProject(local_project_id=p["id"], cloud_project_id="cp_2531"))
    db.commit()
    _edit_locally(db, prd["id"], "\nbox, after relink\n")
    out = _publish(db)
    assert out["published"] == [prd["id"]] and "failed" not in out and "refused" not in out
    latest = fake.specs.spec("cp_2531", prd["id"]).latest
    assert latest.parent_hash == served and "box, after relink" in latest.body
    assert fake.specs.renumberings == []
    wire = json.loads(fake.specs.bodies[-1])
    assert wire["parent_hash"] == served and wire["prd_id"] == prd["id"]
    db.expire_all()
    assert lifecycle.held_parent_hash(db, prd["id"]) == latest.base_hash

    # No console version held: the push names no parent. A clash stores the body under a
    # new console id and this box rewrites the stored id to match (GRPH-2537). The wire
    # body still names the id the box held when it pushed.
    from sqlalchemy import select

    from app.models import PrdRenumber

    db.delete(db.get(SpecPublish, prd["id"]))
    db.commit()
    assert lifecycle.held_parent_hash(db, prd["id"]) is None
    _edit_locally(db, prd["id"], "\nno parent\n")
    forgotten = _publish(db)
    new_id = fake.specs.renumberings[-1]["doc_id"]
    assert forgotten["published"] == [new_id]
    assert "failed" not in forgotten
    bare = json.loads(fake.specs.bodies[-1])
    assert "parent_hash" not in bare and bare["prd_id"] == prd["id"]
    assert fake.specs.renumberings[-1]["was"] == prd["id"]
    assert new_id != prd["id"]
    db.expire_all()
    assert db.get(Prd, (p["id"], prd["id"])) is None
    moved = db.get(Prd, (p["id"], new_id))
    assert moved is not None and moved.spec_id_provisional is False
    notices = list(db.scalars(select(PrdRenumber).where(PrdRenumber.project_id == p["id"])))
    assert [(n.old_id, n.new_id) for n in notices] == [(prd["id"], new_id)]
