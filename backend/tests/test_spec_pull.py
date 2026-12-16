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
