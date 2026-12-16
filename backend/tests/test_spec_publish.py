"""The box publishes its specs (PRDs) to the console (GRPH-1676)."""
import pytest
from sqlalchemy import select

from app.models import Prd, SpecPublish
from app.services import code_sync, spec_publish
from app.services import prds as prd_svc

URL, KEY = "https://console.example", "k"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


class _Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        return self._body


@pytest.fixture()
def console(monkeypatch):
    """Record every spec call; linked box. `console.status` sets the next answers."""
    calls: list[tuple[str, dict, dict]] = []
    state = {"status": 200, "config": {"features": ["specs"]}}

    def get(url, timeout=None):
        assert url == f"{URL}/api/config"
        return _Resp(200, state["config"])

    def post(url, json=None, headers=None, timeout=None):
        assert url == f"{URL}/api/sync/specs"
        calls.append(("POST", json, headers))
        return _Resp(state["status"], state.get("answer"), state.get("headers"))

    def request(method, url, json=None, headers=None, timeout=None):
        assert method == "DELETE" and url == f"{URL}/api/sync/specs"
        calls.append(("DELETE", json, headers))
        return _Resp(state["status"])

    monkeypatch.setattr(spec_publish.httpx, "get", get)
    monkeypatch.setattr(spec_publish.httpx, "post", post)
    monkeypatch.setattr(spec_publish.httpx, "request", request)
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": True})

    class C:
        def mine(self, name="Specs One"):
            return [(op, body, hdr) for op, body, hdr in calls if body["project"] == name]

        def clear(self):
            calls.clear()

    c = C()
    c.status = state
    return c


def _setup(client, auth, name="Specs One"):
    p = client.post("/api/projects", headers=auth, json={"name": name}).json()
    prd = client.post("/api/prds", headers=auth,
                      json={"title": "Spec A", "project_id": p["id"], "template": "standard"}).json()
    return p, prd


def _sync(db):
    db.expire_all()
    return spec_publish.publish_specs(db, cloud_url=URL, api_key=KEY)


def _flag(client, auth, pid, on):
    r = client.put(f"/api/projects/{pid}/publish-to-org", headers=auth, json={"specs": on})
    assert r.status_code == 200


def test_flag_on_publishes_then_an_unchanged_prd_is_not_resent(client, auth, db, console):
    p, prd = _setup(client, auth)
    item = client.post("/api/items", headers=auth,
                       json={"title": "t", "project_id": p["id"], "prd_id": prd["id"]}).json()
    _sync(db)
    sent = console.mine()
    assert [op for op, _, _ in sent] == ["POST"]
    _, body, headers = sent[0]
    row = db.get(Prd, prd["id"])
    assert body["prd_id"] == prd["id"] and body["title"] == "Spec A"
    assert body["status"] == row.status and body["body_markdown"] == row.body
    assert body["base_hash"] == prd_svc.body_hash(row.body)
    assert body["grill"] == {"complete": False, "outstanding": len(prd_svc.DIMENSIONS)}
    assert body["items"] == [item["id"]]
    assert headers["Idempotency-Key"] == spec_publish.idempotency_key(prd["id"], body["base_hash"])
    assert headers["X-API-Key"] == KEY

    console.clear()
    _sync(db)
    assert console.mine() == []


def test_an_edit_publishes_exactly_one_new_version(client, auth, db, console):
    _, prd = _setup(client, auth)
    _sync(db)
    old = console.mine()[0][1]["base_hash"]
    console.clear()
    row = db.get(Prd, prd["id"])
    row.body = (row.body or "") + "\n\n## Added\nmore intent\n"
    db.commit()
    _sync(db)
    sent = console.mine()
    assert len(sent) == 1 and sent[0][0] == "POST"
    assert sent[0][1]["base_hash"] == prd_svc.body_hash(row.body) != old
    assert sent[0][2]["Idempotency-Key"] != spec_publish.idempotency_key(prd["id"], old)
    console.clear()
    _sync(db)
    assert console.mine() == []


def test_a_project_with_the_flag_off_publishes_nothing(client, auth, db, console):
    p, _ = _setup(client, auth)
    _flag(client, auth, p["id"], False)
    _sync(db)
    assert console.mine() == []


def test_flag_off_purges_and_flag_on_republishes(client, auth, db, console):
    p, prd = _setup(client, auth)
    _sync(db)
    console.clear()
    _flag(client, auth, p["id"], False)
    _sync(db)
    assert [(op, b["prd_id"]) for op, b, _ in console.mine()] == [("DELETE", prd["id"])]
    assert db.get(SpecPublish, prd["id"]) is None
    console.clear()
    _sync(db)
    assert console.mine() == []  # purged once, not on every sync
    _flag(client, auth, p["id"], True)
    _sync(db)
    assert [(op, b["prd_id"]) for op, b, _ in console.mine()] == [("POST", prd["id"])]


def test_deleting_a_prd_sends_the_purge(client, auth, db, console):
    _, prd = _setup(client, auth)
    _sync(db)
    console.clear()
    db.delete(db.get(Prd, prd["id"]))
    db.commit()
    _sync(db)
    assert [(op, b["prd_id"]) for op, b, _ in console.mine()] == [("DELETE", prd["id"])]


def test_a_refused_publish_is_retried_on_the_next_sync(client, auth, db, console):
    _, prd = _setup(client, auth)
    console.status["status"] = 503
    out = _sync(db)
    assert any(f["prd_id"] == prd["id"] for f in out["failed"])
    assert db.get(SpecPublish, prd["id"]) is None
    console.status["status"] = 200
    console.clear()
    _sync(db)
    assert [op for op, _, _ in console.mine()] == ["POST"]


def test_an_unlinked_box_neither_publishes_nor_purges(client, auth, db, console, monkeypatch):
    _setup(client, auth)
    _sync(db)
    console.clear()
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": False})
    out = _sync(db)
    assert out["reason"] == "not linked" and console.mine() == []
    assert db.scalars(select(SpecPublish)).first() is not None


def test_the_sync_tail_carries_the_spec_publish(client, auth, db, console, monkeypatch):
    _, prd = _setup(client, auth)
    monkeypatch.setattr(code_sync, "_pull_rules_on_sync", lambda *a: {})
    monkeypatch.setattr(code_sync, "_push_box_on_sync", lambda *a: {})
    out = code_sync._sync_tail(db, URL, KEY)
    assert prd["id"] in out["specs"]["published"]


def test_a_console_that_does_not_advertise_specs_gets_nothing(client, auth, db, console,
                                                             monkeypatch):
    """An older console keeps working unchanged: no POST, no DELETE, no specs key."""
    _setup(client, auth)
    console.status["config"] = {"features": ["item_digests"]}
    assert _sync(db) is None
    assert console.mine() == [] and db.scalars(select(SpecPublish)).first() is None
    monkeypatch.setattr(code_sync, "_pull_rules_on_sync", lambda *a: {})
    monkeypatch.setattr(code_sync, "_push_box_on_sync", lambda *a: {})
    monkeypatch.setattr(code_sync, "_publish_digests_on_sync", lambda *a: None)
    monkeypatch.setattr(code_sync, "_pull_triage_on_sync", lambda *a: None)
    out = code_sync._sync_tail(db, URL, KEY)
    assert out["rules"] == {} and out["box"] == {}
    assert "specs" not in out and "digests" not in out


def test_a_probe_failure_reads_as_not_served(client, auth, db, console, monkeypatch):
    _setup(client, auth)

    def boom(url, timeout=None):
        raise spec_publish.httpx.ConnectError("down")

    monkeypatch.setattr(spec_publish.httpx, "get", boom)
    assert _sync(db) is None and console.mine() == []


def test_a_404_from_the_ingest_is_not_served_not_a_failure(client, auth, db, console):
    """Advertised, then rolled back: the 404 is not retried as a failure every sync."""
    _, prd = _setup(client, auth)
    console.status["status"] = 404
    assert _sync(db) is None
    assert db.get(SpecPublish, prd["id"]) is None
    console.status["status"] = 200
    out = _sync(db)
    assert prd["id"] in out["published"] and "failed" not in out


def test_a_404_on_purge_keeps_the_row_for_a_console_that_serves_specs(client, auth, db,
                                                                     console):
    _, prd = _setup(client, auth)
    _sync(db)
    db.delete(db.get(Prd, prd["id"]))
    db.commit()
    console.status["status"] = 404
    assert _sync(db) is None
    assert db.get(SpecPublish, prd["id"]) is not None  # purged once the console serves it


def test_the_version_label_rides_with_the_spec(client, auth, db, console):
    _, prd = _setup(client, auth)
    row = db.get(Prd, prd["id"])
    row.version = "v1.0"
    db.commit()
    _sync(db)
    assert console.mine()[0][1]["version"] == "v1.0"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_version_sends_no_version_key(client, auth, db, console, blank):
    _, prd = _setup(client, auth)
    row = db.get(Prd, prd["id"])
    row.version = blank
    db.commit()
    _sync(db)
    assert "version" not in console.mine()[0][1]


_TOKEN_2535 = "gb_sync_PINNED_KEY_2535"
_OTHER_2535 = "gb_sync_PINNED_KEY_2535B"
_CLOUD_2535 = "cp_2535"
_DOC_2535 = "OX-P3"


def _linked_box(client, auth, db, monkeypatch, name="Queue One"):
    """A protocol 2 console and one linked project with the specs flag on."""
    from app.models import SyncProject
    from tests.project_sync_fake import FakeConsole

    fake = FakeConsole()
    fake.features["specs"] = True
    fake.add_deployment(_TOKEN_2535, engineer="eng-q", label="box-q")
    fake.add_deployment(_OTHER_2535, engineer="eng-o", label="box-o")
    fake.specs.reach(_CLOUD_2535, _TOKEN_2535, _OTHER_2535)
    fake.install(monkeypatch)
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": True})
    p = client.post("/api/projects", headers=auth, json={"name": name}).json()
    _flag(client, auth, p["id"], True)
    db.add(SyncProject(local_project_id=p["id"], cloud_project_id=_CLOUD_2535))
    db.commit()
    for other in client.get("/api/projects", headers=auth).json():
        if other["id"] == p["id"]:
            continue
        client.put(f"/api/projects/{other['id']}/publish-to-org", headers=auth,
                   json={"specs": False})
        db.add(SyncProject(local_project_id=other["id"],
                           cloud_project_id=f"cp_seed_{other['id']}"))
        fake.specs.reach(f"cp_seed_{other['id']}", _TOKEN_2535)
    db.commit()
    return fake, p


def test_a_version_change_alone_does_not_resend(client, auth, db, console):
    _, prd = _setup(client, auth)
    _sync(db)
    sent = console.mine()[0]
    assert sent[2]["Idempotency-Key"] == spec_publish.idempotency_key(
        prd["id"], sent[1]["base_hash"])
    console.clear()
    row = db.get(Prd, prd["id"])
    row.version = "v9.9"
    db.commit()
    _sync(db)
    assert console.mine() == []


def test_an_unreachable_console_keeps_the_local_change_and_the_next_sync_pushes_it(
        client, auth, db, console, monkeypatch):
    """A local edit made while the console is down stays, queued with its base_hash, and
    is pushed once the console answers. Nothing is discarded."""
    from app.models import SyncOutbox

    p, prd = _setup(client, auth)
    _flag(client, auth, p["id"], True)
    assert prd["id"] in _sync(db)["published"]
    row = db.get(Prd, prd["id"])
    row.body = (row.body or "") + "\n\n## Later\nkept\n"
    db.commit()
    wanted = prd_svc.body_hash(row.body)
    real = spec_publish.httpx.post

    def down(url, json=None, headers=None, timeout=None):
        if isinstance(json, dict) and json.get("prd_id") == prd["id"]:
            raise spec_publish.httpx.ConnectError("down")
        return real(url, json=json, headers=headers, timeout=timeout)

    monkeypatch.setattr(spec_publish.httpx, "post", down)
    out = _sync(db)
    assert any(f["prd_id"] == prd["id"] and f.get("error") == "ConnectError"
               for f in out["failed"])
    assert "kept" in (db.get(Prd, prd["id"]).body or "")
    queued = db.get(SyncOutbox, (p["id"], "spec", prd["id"]))
    assert queued is not None and queued.hash == wanted
    monkeypatch.setattr(spec_publish.httpx, "post", real)
    console.clear()
    out = _sync(db)
    assert prd["id"] in out["published"]
    assert "failed" not in out
    assert db.get(SyncOutbox, (p["id"], "spec", prd["id"])) is None
    sent = console.mine()
    assert len(sent) == 1 and "kept" in sent[0][1]["body_markdown"]


def test_a_linked_box_that_did_not_create_a_prd_pushes_its_edit(
        client, auth, db, monkeypatch):
    """The PRD was written on another deployment. This box edits the pulled copy, keeps
    that edit when the console is unreachable, and the next sync lands it."""
    import httpx

    from app.models import Prd, RemoteSpec, SyncOutbox
    from app.services import spec_pull

    fake, project = _linked_box(client, auth, db, monkeypatch)
    created = httpx.post(
        f"{URL}/api/sync/specs",
        headers=spec_publish.spec_headers(_OTHER_2535, _CLOUD_2535),
        json={"doc_id": _DOC_2535, "kind": "prd", "format": "markdown",
              "base_hash": "c" * 32, "parent_hash": None, "body": "written elsewhere",
              "title": "From elsewhere", "grill_state": "unknown"})
    assert created.status_code == 200, created.text
    parent = created.json()["base_hash"]
    pulled = spec_pull.pull_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    assert _DOC_2535 in pulled["remote"]
    assert db.get(Prd, _DOC_2535) is None
    edited = "written elsewhere\n\nedited here\n"
    queued_edit = spec_publish.edit_pulled_prd(db, _DOC_2535, edited)
    assert queued_edit["parent_hash"] == parent
    real = spec_publish.httpx.post

    def down(url, json=None, headers=None, timeout=None):
        if isinstance(json, dict) and json.get("prd_id") == _DOC_2535:
            raise spec_publish.httpx.ConnectError("down")
        return real(url, json=json, headers=headers, timeout=timeout)

    monkeypatch.setattr(spec_publish.httpx, "post", down)
    refused = spec_publish.publish_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    assert any(f["prd_id"] == _DOC_2535 and f.get("error") == "ConnectError"
               for f in refused["failed"])
    assert db.get(RemoteSpec, _DOC_2535).body == edited
    queued = db.get(SyncOutbox, (project["id"], "spec", _DOC_2535))
    assert queued is not None and queued.hash == queued_edit["base_hash"]
    again = spec_pull.pull_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    assert "error" not in again
    assert db.get(RemoteSpec, _DOC_2535).body == edited  # the pull did not discard it
    monkeypatch.setattr(spec_publish.httpx, "post", real)
    landed = spec_publish.publish_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    assert _DOC_2535 in landed["published"]
    assert db.get(SyncOutbox, (project["id"], "spec", _DOC_2535)) is None
    spec = fake.specs.spec(_CLOUD_2535, _DOC_2535)
    assert spec.latest.body == edited and spec.latest.parent_hash == parent


def test_a_purged_pulled_prd_with_a_queued_edit_is_marked_and_not_pushed_again(
        client, auth, db, monkeypatch):
    """The console purged a pulled PRD this box has edited. The edit stays on the row,
    and a protocol 2 pull marks it not on the console so the next publish does not
    push it again or keep failing to read a version the console no longer holds."""
    import httpx

    from app.models import RemoteSpec, SyncOutbox
    from app.services import spec_pull

    fake, project = _linked_box(client, auth, db, monkeypatch, name="Queue Purged")
    created = httpx.post(
        f"{URL}/api/sync/specs",
        headers=spec_publish.spec_headers(_OTHER_2535, _CLOUD_2535),
        json={"doc_id": _DOC_2535, "kind": "prd", "format": "markdown",
              "base_hash": "c" * 32, "parent_hash": None, "body": "written elsewhere",
              "title": "From elsewhere", "grill_state": "unknown"})
    assert created.status_code == 200, created.text
    pulled = spec_pull.pull_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    assert _DOC_2535 in pulled["remote"]
    edited = "written elsewhere\n\nedited here\n"
    spec_publish.edit_pulled_prd(db, _DOC_2535, edited)
    fake.specs.console_purge(_CLOUD_2535, _DOC_2535)
    posts = len(fake.specs.bodies)

    # Publish runs before the pull, so the first push still cannot read the version.
    first = spec_publish.publish_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    assert any(f.get("prd_id") == _DOC_2535 and f.get("error") == "version unreadable"
               for f in first["failed"])
    assert len(fake.specs.bodies) == posts

    marked = spec_pull.pull_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    db.expire_all()
    row = db.get(RemoteSpec, _DOC_2535)
    assert row is not None and row.body == edited and row.not_on_console_at is not None
    assert spec_pull.not_on_console(db, project["id"]) == [_DOC_2535]
    assert marked["not_on_console"] == [_DOC_2535]
    assert db.get(SyncOutbox, (project["id"], "spec", _DOC_2535)) is not None

    # The edit is kept and is not pushed again. The person has already been told.
    again_pub = spec_publish.publish_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    assert "failed" not in again_pub and _DOC_2535 not in again_pub["published"]
    assert len(fake.specs.bodies) == posts
    again_pull = spec_pull.pull_specs(db, cloud_url=URL, api_key=_TOKEN_2535)
    db.expire_all()
    row = db.get(RemoteSpec, _DOC_2535)
    assert row.body == edited and row.not_on_console_at is not None
    assert spec_pull.not_on_console(db, project["id"]) == [_DOC_2535]
    assert again_pull["not_on_console"] == [_DOC_2535]
    assert db.get(SyncOutbox, (project["id"], "spec", _DOC_2535)) is not None
    assert fake.specs.spec(_CLOUD_2535, _DOC_2535) is None


def test_an_unknown_parent_without_the_protocol_marker_is_still_retried(
        client, auth, db, console):
    """A 409 that does not speak protocol 2 is not the contract's refusal: it is retried."""
    _, prd = _setup(client, auth)
    console.status["status"] = 409
    console.status["answer"] = {"detail": "unknown_parent"}
    out = _sync(db)
    assert any(f["prd_id"] == prd["id"] and f["status"] == 409 for f in out["failed"])
    assert "refused" not in out and "not_on_console" not in out
    assert db.get(SpecPublish, prd["id"]) is None
    console.status["status"] = 200
    console.status.pop("answer", None)
    console.clear()
    _sync(db)
    assert [op for op, _, _ in console.mine()] == ["POST"]


# ---- GRPH-2536: unknown_parent is kept and not retried; a stored:false repeat lands -------

_TOKEN_2536 = "gb_sync_PINNED_KEY_2536"


def _p2(client, auth, db, monkeypatch, *, name="Refusal One"):
    """A protocol 2 contract fake, one mapped project, and every other project not publishing."""
    from app.models import SyncProject
    from tests.project_sync_fake import FakeConsole

    fake = FakeConsole()
    fake.features["specs"] = True
    fake.add_deployment(_TOKEN_2536, engineer="eng-r", label="box-r")
    fake.specs.reach("cp_2536", _TOKEN_2536)
    fake.install(monkeypatch)
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": True})
    p, prd = _setup(client, auth, name)
    db.add(SyncProject(local_project_id=p["id"], cloud_project_id="cp_2536"))
    for other in client.get("/api/projects", headers=auth).json():
        if other["id"] == p["id"]:
            continue
        client.put(f"/api/projects/{other['id']}/publish-to-org", headers=auth,
                   json={"specs": False})
        cloud = f"cp_seed_{other['id']}"
        db.add(SyncProject(local_project_id=other["id"], cloud_project_id=cloud))
        fake.specs.reach(cloud, _TOKEN_2536)
    db.commit()
    return fake, p, prd


def _publish(db):
    db.expire_all()
    return spec_publish.publish_specs(db, cloud_url=URL, api_key=_TOKEN_2536)


def _posts(fake, prd_id):
    return [b for b in fake.specs.bodies if prd_id.encode() in b]


def _edit(db, prd_id, extra):
    row = db.get(Prd, prd_id)
    row.body = (row.body or "") + extra
    db.commit()
    return row.body


def test_unknown_parent_keeps_the_copy_tells_the_person_and_is_not_pushed_again(
        client, auth, db, monkeypatch):
    fake, _, prd = _p2(client, auth, db, monkeypatch)
    assert prd["id"] in _publish(db)["published"]
    kept = _edit(db, prd["id"], "\n\n## Local\nstill mine\n")
    fake.specs.console_purge("cp_2536", prd["id"])
    before = len(_posts(fake, prd["id"]))

    out = _publish(db)
    assert out["refused"] == [{"prd_id": prd["id"], "reason": "unknown_parent"}]
    assert out["not_on_console"] == [prd["id"]]
    assert "failed" not in out and out["published"] == []
    db.expire_all()
    assert db.get(Prd, prd["id"]).body == kept
    row = db.get(SpecPublish, prd["id"])
    assert row is not None and row.not_on_console_at is not None
    assert fake.specs.spec("cp_2536", prd["id"]) is None
    assert len(_posts(fake, prd["id"])) == before + 1

    _edit(db, prd["id"], "\n\n## Again\nstill not pushed\n")
    again = _publish(db)
    assert again["published"] == [] and again["not_on_console"] == [prd["id"]]
    assert "refused" not in again and "failed" not in again
    assert len(_posts(fake, prd["id"])) == before + 1
    assert "still mine" in db.get(Prd, prd["id"]).body
    assert "still not pushed" in db.get(Prd, prd["id"]).body


def test_a_repeat_of_a_held_base_hash_with_stored_false_counts_as_landed(
        client, auth, db, monkeypatch):
    """The console already stored this version and the answer was lost. The retry's
    `200 stored: false` is landed, so the box does not keep sending it."""
    fake, _, prd = _p2(client, auth, db, monkeypatch)
    first = _publish(db)
    assert prd["id"] in first["published"]
    spec = fake.specs.spec("cp_2536", prd["id"])
    assert len(spec.versions) == 1 and spec.versions[0].base_hash
    db.delete(db.get(SpecPublish, prd["id"]))
    db.commit()

    out = _publish(db)
    assert prd["id"] in out["published"] and "failed" not in out and "refused" not in out
    assert len(fake.specs.spec("cp_2536", prd["id"]).versions) == 1
    db.expire_all()
    assert db.get(SpecPublish, prd["id"]) is not None
    assert db.get(SpecPublish, prd["id"]).not_on_console_at is None
    sent = len(_posts(fake, prd["id"]))
    assert _publish(db)["published"] == []
    assert len(_posts(fake, prd["id"])) == sent


def test_a_behind_refusal_is_not_treated_as_unknown_parent(client, auth, db, monkeypatch):
    """`stale_base_hash` names a newer console version. It stays a retry, not a mark."""
    fake, _, prd = _p2(client, auth, db, monkeypatch)
    _publish(db)
    parent = db.get(SpecPublish, prd["id"]).held_hash
    _edit(db, prd["id"], "\n\n## Second\nlanded\n")
    assert prd["id"] in _publish(db)["published"]
    db.expire_all()
    row = db.get(SpecPublish, prd["id"])
    row.held_hash = parent
    db.commit()
    _edit(db, prd["id"], "\n\n## Third\nlocal only\n")
    before = len(_posts(fake, prd["id"]))

    out = _publish(db)
    assert any(f["prd_id"] == prd["id"] and f["status"] == 409 for f in out["failed"])
    assert "refused" not in out and "not_on_console" not in out
    db.expire_all()
    assert db.get(SpecPublish, prd["id"]).not_on_console_at is None
    assert len(_posts(fake, prd["id"])) == before + 1
    assert fake.specs.refusals[-1][3]["detail"] == "stale_base_hash"

    retried = _publish(db)
    assert any(f["prd_id"] == prd["id"] for f in retried["failed"])
    assert len(_posts(fake, prd["id"])) == before + 2
