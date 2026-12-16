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
    # The seeded projects are not mapped: they publish nothing and pull by name.
    for other in client.get("/api/projects", headers=auth).json():
        if other["id"] != p["id"]:
            client.put(f"/api/projects/{other['id']}/publish-to-org", headers=auth,
                       json={"specs": False})
            fake.specs.reach(other["name"].strip(), _TOKEN_2531)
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
