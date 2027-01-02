"""Publishing, the credential transfer and unpublishing an installation (GRPH-2852, P136).

The wire is `docs/installations-contract.md`; `Console` below answers its catalog POST, the
credential call and the DELETE as that file says. Organised by the claim each group defends:

- a published row carries no secret, and its `base_hash` is the whole row;
- `stale_base_hash` and `unknown_parent` keep both versions, and a pull does not overwrite
  the box's change;
- the transfer: a send before a fingerprint is stored is the transfer or its retry, and a
  `holder_set` to it lands; a rotation carries the fingerprint, and a wrong one does not land;
- unpublishing drops the catalog row and keeps a key this box still holds.
"""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from app.db import SessionLocal
from app.models import (
    Installation,
    InstallationGrant,
    InstallationToken,
    OriginAppKey,
    Project,
    SyncLink,
    SyncProject,
    utcnow,
)
from app.security import secrets
from app.services import installation_sync as sync
from app.services import origin_app
from app.services import projects as svc

CONSOLE = "https://console.example"
TOKEN = "gb_dep_PUBLISH_TOKEN_MUST_NOT_LEAK_77aa"
SECRET = "-----BEGIN PRIVATE KEY-----SECRET_MUST_NOT_LEAK_3f1e"
PATH = "/api/sync/installations"
BASE = "/api/settings/installations"
SECRET_FIELDS = ("secret", "token", "private_key", "credential", "pat")


class Console:
    """The console's side of draft 1 for one org: rows, versions it ever held, its secret."""

    def __init__(self):
        self.revision = 0
        self.rows: dict[str, dict] = {}
        self.held: set[str] = set()  # every base_hash ever stored
        self.secrets: dict[str, tuple[str, str]] = {}  # id -> (secret, fingerprint)
        self.requests: list[dict] = []
        self.answer = None
        self.next_id = 0
        self.changed: dict[str, int] = {}  # id -> the revision that last changed the row
        self.removed: dict[str, int] = {}  # id -> the revision that deleted it

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def install(self, monkeypatch) -> "Console":
        real = httpx.Client

        def _client(*args, **kwargs):
            kwargs["transport"] = self.transport()
            return real(*args, **kwargs)

        monkeypatch.setattr(sync.httpx, "Client", _client)
        return self

    def calls(self, method: str, suffix: str = "") -> list[dict]:
        return [r for r in self.requests
                if r["method"] == method and r["path"].endswith(suffix)]

    def gets(self) -> list[dict]:
        return [r["params"] for r in self.requests if r["method"] == "GET"]

    def _bump(self, ins_id: str) -> None:
        self.revision += 1
        self.changed[ins_id] = self.revision

    def _catalog(self, raw: str | None) -> httpx.Response:
        """The contract's GET: no `since` is a snapshot, a `since` is only what changed."""
        if raw is None:
            return httpx.Response(200, json={"revision": self.revision, "mode": "snapshot",
                                             "installations": list(self.rows.values())})
        since = int(raw)
        if since > self.revision:
            return httpx.Response(409, json={"detail": "unknown_revision",
                                             "revision": self.revision})
        return httpx.Response(200, json={
            "revision": self.revision, "mode": "delta",
            "installations": [row for i, row in self.rows.items() if self.changed[i] > since],
            "removed": sorted(i for i, rev in self.removed.items()
                              if rev > since and i not in self.rows)})

    def edit(self, ins_id: str, **fields) -> None:
        """Somebody else changed the row on the console."""
        self._bump(ins_id)
        row = {**self.rows[ins_id], **fields, "base_hash": f"console-{self.revision}"}
        self.rows[ins_id] = row
        self.held.add(row["base_hash"])

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append({"method": request.method, "path": request.url.path,
                              "body": body, "params": dict(request.url.params)})
        if self.answer is not None:
            answer, self.answer = self.answer, None
            if isinstance(answer, Exception):
                raise answer
            return answer
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "A sync credential is required."})
        path, method = request.url.path, request.method
        if path == PATH and method == "GET":
            return self._catalog(request.url.params.get("since"))
        if path == PATH and method == "POST":
            return self._publish(body)
        ins_id = path[len(PATH) + 1:].split("/")[0]
        if ins_id not in self.rows:
            return httpx.Response(404, json={"detail": "unknown_installation"})
        if path.endswith("/credential") and method == "POST":
            return self._credential(ins_id, body)
        if method == "DELETE":
            self.revision += 1
            self.removed[ins_id] = self.revision
            del self.rows[ins_id]
            self.secrets.pop(ins_id, None)
            return httpx.Response(200, json={"id": ins_id, "revision": self.revision,
                                             "deleted": True})
        return httpx.Response(404, json={"detail": "Not Found"})

    def _publish(self, body: dict) -> httpx.Response:
        if any(k in body for k in SECRET_FIELDS):
            return httpx.Response(400, json={"detail": "secret_not_in_catalog"})
        ins_id, parent, pushed = body["id"], body["parent_hash"], body["base_hash"]
        current = self.rows.get(ins_id) if ins_id else None
        if current is not None and current["base_hash"] == pushed:
            return httpx.Response(200, json={"id": ins_id, "base_hash": pushed,
                                             "revision": self.revision, "stored": False})
        if parent is not None and parent not in self.held:
            return httpx.Response(409, json={"detail": "unknown_parent"})
        if current is not None and parent != current["base_hash"]:
            return httpx.Response(409, json={"detail": "stale_base_hash",
                                             "current_hash": current["base_hash"]})
        if ins_id is None:
            self.next_id += 1
            ins_id = f"cin_{self.next_id}"
        self._bump(ins_id)
        holder = current["holder"] if current else "box"
        row = {k: v for k, v in body.items() if k not in ("parent_hash",)}
        row.update(id=ins_id, holder=holder, base_hash=pushed,
                   fingerprint=current["fingerprint"] if current else None)
        self.rows[ins_id] = row
        self.held.add(pushed)
        return httpx.Response(200, json={"id": ins_id, "base_hash": pushed,
                                         "revision": self.revision, "stored": True})

    def _credential(self, ins_id: str, body: dict) -> httpx.Response:
        held = self.secrets.get(ins_id)
        if held is not None and body.get("fingerprint") != held[1]:
            return httpx.Response(409, json={"detail": "holder_set", "fingerprint": held[1]})
        fingerprint = f"SHA256:{len(self.secrets) + 1}-{body['secret'][-4:]}"
        self.secrets[ins_id] = (body["secret"], fingerprint)
        self._bump(ins_id)
        self.rows[ins_id] = {**self.rows[ins_id], "holder": "org", "fingerprint": fingerprint}
        self.rows[ins_id].pop("holder_deployment", None)
        return httpx.Response(200, json={"fingerprint": fingerprint, "holder": "org",
                                         "revision": self.revision})


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def console():
    return Console()


@pytest.fixture()
def linked(db):
    db.add(SyncLink(id="instance", console_url=CONSOLE, cloud_url=CONSOLE,
                    token_enc=secrets.encrypt(TOKEN), deployment_id="dep_this",
                    instance_id="dep_this"))
    db.add(Project(id="local-app", name="App", tag="APP"))
    db.add(SyncProject(local_project_id="local-app", cloud_project_id="prj_1"))
    db.commit()


def _local(db, **kw) -> str:
    grants = kw.pop("grants", [{"project_id": "local-app", "repo_url": "github.com/acme/app"},
                               {"project_id": "local-app", "repo_url": "github.com/acme/web"}])
    inst = svc.save_installation(db, connector="github", shelf="forge", account_label="acme",
                                 permissions=["contents:write", "checks:read"],
                                 holder_deployment_id="dep_this", grants=grants, **kw)
    db.commit()
    return inst.id


def _publish(db, console, ins_id, **kw):
    out = sync.publish_installation(db, installation_id=ins_id, transport=console.transport(),
                                    **kw)
    db.expire_all()
    return out


def _send(db, console, ins_id, secret=SECRET, **kw):
    out = sync.transfer_credential(db, installation_id=ins_id, secret=secret,
                                   transport=console.transport(), **kw)
    db.expire_all()
    return out


def _published(db, console) -> str:
    out = _publish(db, console, _local(db))
    assert out.status == "published", out
    return out.id


# ---- a published row carries no secret, and its hash is the whole row -----------------------


def test_a_first_publish_sends_no_id_no_parent_and_takes_the_consoles_id(db, console, linked):
    local_id = _local(db)
    out = _publish(db, console, local_id)

    assert out.status == "published" and out.id == "cin_1"
    sent = console.calls("POST")[0]["body"]
    assert sent["id"] is None and sent["parent_hash"] is None
    assert sent["grants"] == [{"project": "prj_1", "repo": "github.com/acme/app"},
                              {"project": "prj_1", "repo": "github.com/acme/web"}]
    assert sent["holder"] == "box" and sent["holder_deployment"] == "dep_this"
    assert db.get(Installation, local_id) is None
    row = db.get(Installation, "cin_1")
    assert row.base_hash == sent["base_hash"] and len(row.grants) == 2
    assert row.grants[0].project_id == "local-app"  # still this box's project


def _origin_with_key(db) -> tuple[str, str]:
    """A box-held Origin installation with its App key stored, never published."""
    inst = svc.save_installation(
        db, connector="origin", shelf="forge", account_label="acme",
        holder_deployment_id="dep_this",
        grants=[{"project_id": "local-app", "repo_url": "cursor.com/codebase/acme/app"}])
    pem = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    origin_app.store_key(db, installation_id=inst.id, app_id="app_1",
                         origin_installation_id="oin_1", secret=pem)
    db.commit()
    return inst.id, pem


@pytest.mark.parametrize("fresh_session", [False, True])
def test_a_first_publish_keeps_the_origin_app_key_under_the_consoles_id(
        db, console, linked, fresh_session):
    """The console's id replaces the box's on a first publish. The Origin App key hangs off
    the installation with ON DELETE CASCADE, so it has to move with the row, not die with
    the old one. Both with the key row already in the session and with it only on disk."""
    local_id, pem = _origin_with_key(db)
    assert origin_app.holds_key(db, local_id)
    before = db.get(OriginAppKey, local_id)
    fingerprint, stored = before.key_fingerprint, before.private_key
    if fresh_session:
        db.expunge_all()

    out = _publish(db, console, local_id)

    assert out.status == "published" and out.id == "cin_1"
    assert origin_app.holds_key(db, "cin_1"), "the key was lost on the first publish"
    assert not origin_app.holds_key(db, local_id)
    key = db.get(OriginAppKey, "cin_1")
    assert (key.app_id, key.origin_installation_id) == ("app_1", "oin_1")
    assert key.private_key == stored and secrets.decrypt(stored) == pem
    assert key.key_fingerprint == fingerprint
    assert db.get(Installation, "cin_1").key_fingerprint == fingerprint
    assert db.query(OriginAppKey).count() == 1
    with SessionLocal() as other:  # committed, not only this session's view
        assert origin_app.holds_key(other, "cin_1")


def test_a_first_publish_moves_the_grants_and_leaves_none_behind(db, console, linked):
    local_id = _local(db)
    grant_ids = [g.id for g in db.get(Installation, local_id).grants]

    assert _publish(db, console, local_id).id == "cin_1"

    rows = db.query(InstallationGrant).order_by(InstallationGrant.id).all()
    assert [g.id for g in rows] == grant_ids
    assert {g.installation_id for g in rows} == {"cin_1"}


def test_a_first_publish_keeps_the_cached_token_under_the_consoles_id(db, console, linked):
    """The cached token (GRPH-2870) hangs off the installation with ON DELETE CASCADE. The
    credential did not change, so the row moves to the console's id and is not minted again."""
    local_id = _local(db)
    expires = utcnow() + timedelta(minutes=10)
    db.add(InstallationToken(installation_id=local_id, repo="github.com/acme/widgets",
                             token=secrets.encrypt("ghs_cached"), forge="github",
                             expires_at=expires))
    db.commit()
    token_id = db.query(InstallationToken).one().id

    assert _publish(db, console, local_id).id == "cin_1"

    row = db.query(InstallationToken).one()
    assert (row.id, row.installation_id, row.repo) == (token_id, "cin_1",
                                                       "github.com/acme/widgets")
    assert secrets.decrypt(row.token) == "ghs_cached"
    with SessionLocal() as other:
        on_disk = other.query(InstallationToken).one()
        assert (on_disk.id, on_disk.installation_id) == (token_id, "cin_1")


def test_every_table_that_points_at_an_installation_is_carried_across_a_rekey():
    """The rekey reads its children off the metadata. This names them, so a new table that
    hangs off `installations.id` shows up here and is looked at."""
    assert sorted(f"{c.table.name}.{c.name}" for c in sync._children_of_installation()) == [
        "gitlab_minted_tokens.installation_id",
        "gitlab_service_accounts.installation_id", "installation_grants.installation_id",
        "installation_tokens.installation_id",
        "origin_app_keys.installation_id"]


def test_a_published_row_contains_no_secret_after_a_transfer_either(db, console, linked):
    ins_id = _published(db, console)
    assert _send(db, console, ins_id).status == "landed"
    db.get(Installation, ins_id).account_label = "acme-renamed"
    db.commit()

    assert _publish(db, console, ins_id).status == "published"

    for call in console.calls("POST", PATH):
        assert not set(call["body"]) & set(SECRET_FIELDS)
        assert SECRET not in json.dumps(call["body"])
    sends = [c for c in console.requests if SECRET in json.dumps(c["body"])]
    assert [c["path"] for c in sends] == [f"{PATH}/{ins_id}/credential"]


def test_removing_one_grant_changes_the_base_hash(db, console, linked):
    ins_id = _published(db, console)
    before = db.get(Installation, ins_id).base_hash
    inst = db.get(Installation, ins_id)
    inst.grants.remove(inst.grants[1])
    db.commit()

    out = _publish(db, console, ins_id)

    assert out.status == "published" and out.base_hash != before
    assert console.calls("POST")[-1]["body"]["parent_hash"] == before


def test_the_permission_order_alone_is_not_a_change():
    body = {"account": "a", "permissions": ["x", "y"], "grants": [], "holder": "box"}
    assert sync.row_hash(body) == sync.row_hash({**body, "permissions": ["y", "x"]})
    assert sync.row_hash(body) != sync.row_hash({**body, "holder": "org"})
    assert sync.row_hash(body) != sync.row_hash({**body, "account": "b"})


def test_a_repeat_of_a_held_version_is_unchanged(db, console, linked):
    ins_id = _published(db, console)
    out = _publish(db, console, ins_id)
    assert out.status == "unchanged" and out.id == ins_id


def test_a_grant_onto_a_project_the_console_has_not_got_is_refused_before_any_call(
        db, console, linked):
    db.add(Project(id="private", name="P", tag="PRV"))
    db.commit()
    ins_id = _local(db, grants=[{"project_id": "private", "repo_url": "github.com/acme/p"}])

    out = _publish(db, console, ins_id)

    assert out.status == "refused" and out.reason == "project_not_published"
    assert "private" in out.detail and console.requests == []


@pytest.mark.parametrize("answer,status", [
    (httpx.ConnectTimeout("slow"), "unknown"),
    (httpx.Response(503, json={"detail": "The org was unreachable."}), "unknown"),
    (httpx.Response(400, json={"detail": "unknown_shelf"}), "refused"),
])
def test_a_publish_with_no_answer_or_a_refusal_changes_nothing(
        db, console, linked, answer, status):
    local_id = _local(db)
    console.answer = answer
    out = _publish(db, console, local_id)
    assert out.status == status
    assert db.get(Installation, local_id).base_hash is None


# ---- a refused publish keeps both versions ---------------------------------------------------


def test_stale_base_hash_keeps_both_versions_and_names_current_hash(db, console, linked):
    ins_id = _published(db, console)
    console.edit(ins_id, account="acme-console")
    db.get(Installation, ins_id).account_label = "acme-box"
    db.commit()

    out = _publish(db, console, ins_id)

    current = console.rows[ins_id]["base_hash"]
    assert out.status == "conflict" and out.reason == "stale_base_hash"
    assert out.current_hash == current
    assert console.rows[ins_id]["account"] == "acme-console"
    view = svc.installation_view(db.get(Installation, ins_id))
    assert view["account_label"] == "acme-box"
    assert view["publish_conflict"] == {"reason": "stale_base_hash", "current_hash": current}

    sync.pull_catalog(db, transport=console.transport())
    db.expire_all()
    assert db.get(Installation, ins_id).account_label == "acme-box"  # the pull kept it


def test_a_person_can_publish_over_the_current_version_or_discard_the_change(
        db, console, linked):
    ins_id = _published(db, console)
    console.edit(ins_id, account="acme-console")
    db.get(Installation, ins_id).account_label = "acme-box"
    db.commit()
    assert _publish(db, console, ins_id).status == "conflict"
    assert _publish(db, console, ins_id).status == "conflict"  # not pushed over by itself

    out = _publish(db, console, ins_id, over_current=True)

    assert out.status == "published"
    assert console.rows[ins_id]["account"] == "acme-box"
    assert db.get(Installation, ins_id).publish_conflict is None

    console.edit(ins_id, account="acme-again")
    db.get(Installation, ins_id).account_label = "mine"
    db.commit()
    assert _publish(db, console, ins_id).status == "conflict"
    assert sync.discard_local_change(db, installation_id=ins_id)
    sync.pull_catalog(db, transport=console.transport())
    db.expire_all()
    assert db.get(Installation, ins_id).account_label == "acme-again"


def _pull(db, console) -> dict:
    out = sync.pull_catalog(db, transport=console.transport())
    db.expire_all()
    return out


def test_a_discard_after_a_pull_that_skipped_the_consoles_row_still_takes_it(
        db, console, linked):
    """The bounce on 7d3fb6235: the pull made during the conflict moves the revision past the
    console's edit, so only a snapshot brings that row back after the discard."""
    ins_id = _published(db, console)
    _pull(db, console)  # the box is at the console's revision before anything moves
    console.edit(ins_id, account="acme-console")
    db.get(Installation, ins_id).account_label = "acme-box"
    db.commit()
    assert _publish(db, console, ins_id).status == "conflict"

    during = _pull(db, console)  # a delta that carries the console's row; the box skips it
    assert console.gets()[-1] == {"since": "1"}
    assert during["catalog"]["revision"] == console.revision
    assert db.get(Installation, ins_id).account_label == "acme-box"
    assert _pull(db, console)["shelves"]["forge"][0]["account_label"] == "acme-box"
    assert console.gets()[-1] == {"since": str(console.revision)}  # an empty delta

    assert sync.discard_local_change(db, installation_id=ins_id)
    after = _pull(db, console)

    assert console.gets()[-1] == {}  # the pull after a discard is a snapshot
    row = db.get(Installation, ins_id)
    assert row.account_label == "acme-console"
    assert row.base_hash == console.rows[ins_id]["base_hash"]
    assert row.publish_conflict is None
    assert after["catalog"]["state"] == "known"
    assert after["catalog"]["revision"] == console.revision
    _pull(db, console)
    assert console.gets()[-1] == {"since": str(console.revision)}  # and deltas resume


def test_a_discard_whose_snapshot_fails_is_unknown_and_the_next_pull_snapshots_again(
        db, console, linked):
    ins_id = _published(db, console)
    _pull(db, console)
    console.edit(ins_id, account="acme-console")
    db.get(Installation, ins_id).account_label = "acme-box"
    db.commit()
    assert _publish(db, console, ins_id).status == "conflict"
    _pull(db, console)
    assert sync.discard_local_change(db, installation_id=ins_id)

    console.answer = httpx.ReadTimeout("slow")
    failed = _pull(db, console)
    assert failed["catalog"]["state"] == "unknown"
    assert db.get(Installation, ins_id).account_label == "acme-box"  # the cache stays

    _pull(db, console)
    assert console.gets()[-1] == {}
    assert db.get(Installation, ins_id).account_label == "acme-console"


def test_unknown_parent_keeps_the_copy_and_is_not_pushed_over(db, console, linked):
    ins_id = _published(db, console)
    db.get(Installation, ins_id).base_hash = "purged-version"
    db.get(Installation, ins_id).account_label = "acme-box"
    db.commit()

    out = _publish(db, console, ins_id)

    assert out.status == "conflict" and out.reason == "unknown_parent"
    assert db.get(Installation, ins_id).account_label == "acme-box"
    assert _publish(db, console, ins_id, over_current=True).reason == "no_current_hash"


# ---- the transfer ----------------------------------------------------------------------------


def test_a_transfer_lands_names_the_org_and_says_to_drop_the_copy(db, console, linked):
    ins_id = _published(db, console)

    out = _send(db, console, ins_id)

    assert out.status == "landed" and not out.rotation and out.drop_local_copy
    assert "fingerprint" not in console.calls("POST", "/credential")[0]["body"]
    row = db.get(Installation, ins_id)
    assert row.holder == "org" and row.holder_deployment_id is None
    assert row.key_fingerprint == out.fingerprint and not row.local_copy
    assert SECRET not in repr(out) and SECRET not in json.dumps(svc.installation_view(row))


def test_a_transfer_with_local_copy_names_both_holders(db, console, linked):
    ins_id = _published(db, console)
    out = _send(db, console, ins_id, local_copy=True)
    assert out.status == "landed" and not out.drop_local_copy
    assert svc.installation_view(db.get(Installation, ins_id))["holders"] == ["org", "box"]


def test_a_lost_response_retried_finds_holder_set_and_lands(db, console, linked):
    ins_id = _published(db, console)
    # The console stored the first send; its answer never arrived.
    console._credential(ins_id, {"secret": SECRET})
    stored = console.secrets[ins_id]

    out = _send(db, console, ins_id)  # the retry, same secret, no fingerprint

    assert out.status == "landed" and out.reason == "holder_set" and not out.rotation
    assert out.fingerprint == stored[1] and out.drop_local_copy
    assert console.secrets[ins_id] == stored
    assert db.get(Installation, ins_id).key_fingerprint == stored[1]


def test_no_answer_is_unknown_and_changes_nothing(db, console, linked):
    ins_id = _published(db, console)
    console.answer = httpx.ReadTimeout("lost")
    out = _send(db, console, ins_id)
    assert out.status == "unknown" and not out.drop_local_copy
    assert db.get(Installation, ins_id).holder == "box"


def test_a_rotation_carries_the_fingerprint_and_a_wrong_one_does_not_land(db, console, linked):
    ins_id = _published(db, console)
    first = _send(db, console, ins_id)
    stored = console.secrets[ins_id]

    db.get(Installation, ins_id).key_fingerprint = "SHA256:wrong"
    db.commit()
    wrong = _send(db, console, ins_id, secret="NEW-SECRET-1")
    assert wrong.status == "refused" and wrong.reason == "holder_set" and wrong.rotation
    assert not wrong.drop_local_copy
    assert console.secrets[ins_id] == stored  # unchanged
    assert db.get(Installation, ins_id).key_fingerprint == "SHA256:wrong"

    db.get(Installation, ins_id).key_fingerprint = first.fingerprint
    db.commit()
    right = _send(db, console, ins_id, secret="NEW-SECRET-2")
    assert right.status == "landed" and right.rotation
    assert console.calls("POST", "/credential")[-1]["body"]["fingerprint"] == first.fingerprint
    assert console.secrets[ins_id][0] == "NEW-SECRET-2"


def test_a_linear_or_unpublished_row_sends_no_secret(db, console, linked):
    unpublished = _local(db)
    assert _send(db, console, unpublished).reason == "not_published"
    linear = svc.save_installation(db, connector="linear", shelf="tracker")
    linear.base_hash = "h"
    db.commit()
    assert _send(db, console, linear.id).reason == "linear_credential_stays_on_box"
    assert console.requests == []


# ---- unpublishing ----------------------------------------------------------------------------


def test_unpublishing_a_box_held_row_keeps_the_key_holders_row(db, console, linked):
    ins_id = _published(db, console)
    out = sync.unpublish_installation(db, installation_id=ins_id,
                                      transport=console.transport())
    db.expire_all()
    assert out.status == "deleted" and ins_id not in console.rows
    row = db.get(Installation, ins_id)
    assert row is not None and row.base_hash is None  # this box still holds its key


def test_unpublishing_an_org_held_row_drops_it_and_a_second_delete_is_still_gone(
        db, console, linked):
    ins_id = _published(db, console)
    _send(db, console, ins_id)
    out = sync.unpublish_installation(db, installation_id=ins_id,
                                      transport=console.transport())
    db.expire_all()
    assert out.status == "deleted" and db.get(Installation, ins_id) is None
    assert console.calls("DELETE")[0]["path"] == f"{PATH}/{ins_id}"


def test_unpublishing_against_a_console_that_does_not_serve_it_changes_nothing(
        db, console, linked):
    ins_id = _published(db, console)
    console.answer = httpx.Response(404, json={"detail": "Not Found"})
    out = sync.unpublish_installation(db, installation_id=ins_id,
                                      transport=console.transport())
    assert out.status == "refused"
    db.expire_all()
    assert db.get(Installation, ins_id).base_hash is not None


# ---- the Settings routes ---------------------------------------------------------------------


def test_the_routes_publish_transfer_and_unpublish_without_echoing_the_secret(
        client, auth, db, console, linked, monkeypatch):
    console.install(monkeypatch)
    local_id = _local(db)

    pub = client.post(f"{BASE}/{local_id}/publish", headers=auth)
    assert pub.status_code == 200, pub.text
    ins_id = pub.json()["result"]["id"]
    assert pub.json()["result"]["status"] == "published"

    sent = client.post(f"{BASE}/{ins_id}/credential", headers=auth,
                       json={"secret": SECRET, "local_copy": True})
    assert sent.status_code == 200, sent.text
    assert sent.json()["result"]["status"] == "landed"
    assert SECRET not in sent.text
    row = sent.json()["shelves"]["forge"][0]
    assert row["holders"] == ["org", "box"]

    gone = client.delete(f"{BASE}/{ins_id}/publish", headers=auth)
    assert gone.status_code == 200 and gone.json()["result"]["status"] == "deleted"

    none = client.post(f"{BASE}/{ins_id}/discard-local-change", headers=auth)
    assert none.status_code == 200 and none.json()["result"] == {"status": "no_conflict"}


def test_the_discard_route_clears_the_conflict_and_the_next_pull_takes_the_consoles_row(
        client, auth, db, console, linked, monkeypatch):
    console.install(monkeypatch)
    ins_id = _published(db, console)
    assert client.post(f"{BASE}/pull", headers=auth).json()["catalog"]["revision"] == 1
    console.edit(ins_id, account="acme-console")
    db.get(Installation, ins_id).account_label = "acme-box"
    db.commit()

    refused = client.post(f"{BASE}/{ins_id}/publish", headers=auth).json()
    assert refused["result"]["status"] == "conflict"
    assert refused["result"]["current_hash"] == console.rows[ins_id]["base_hash"]
    row = refused["shelves"]["forge"][0]
    assert row["account_label"] == "acme-box"
    assert row["publish_conflict"]["reason"] == "stale_base_hash"
    assert client.post(f"{BASE}/pull", headers=auth).json()["shelves"]["forge"][0][
        "account_label"] == "acme-box"

    gone = client.post(f"{BASE}/{ins_id}/discard-local-change", headers=auth)
    assert gone.status_code == 200 and gone.json()["result"] == {"status": "discarded"}
    assert gone.json()["shelves"]["forge"][0]["publish_conflict"] is None

    after = client.post(f"{BASE}/pull", headers=auth).json()
    assert console.gets()[-1] == {}
    assert after["shelves"]["forge"][0]["account_label"] == "acme-console"


@pytest.mark.parametrize("method,suffix", [("POST", "/publish"), ("POST", "/credential"),
                                           ("DELETE", "/publish")])
def test_the_publish_routes_need_a_logged_in_person(client, method, suffix):
    assert client.request(method, f"{BASE}/ins_x{suffix}",
                          json={"secret": "s"}).status_code == 401


# ---- unlinking the deployment ----------------------------------------------------------------


def test_unlinking_drops_org_tokens_and_keys_but_keeps_a_held_or_local_copy_key(
        db, console, linked):
    org_only = _published(db, console)
    assert _send(db, console, org_only).status == "landed"
    copied = _publish(db, console, _local(db, grants=[{"project_id": "local-app", "repo_url": "github.com/acme/x"}])).id
    assert _send(db, console, copied, local_copy=True).status == "landed"
    box_held = _publish(db, console, _local(db, grants=[{"project_id": "local-app", "repo_url": "github.com/acme/x"}])).id
    for iid in (org_only, copied, box_held):
        db.add(InstallationToken(installation_id=iid, repo="github.com/acme/app",
                                 token=secrets.encrypt("tok"),
                                 expires_at=utcnow() + timedelta(minutes=5)))
    db.commit()

    out = sync.release_on_unlink(db)
    db.commit()
    db.expire_all()

    assert out == {"tokens_dropped": 2, "rows_dropped": 1, "keys_kept": 1}
    assert db.get(Installation, org_only) is None
    assert db.get(Installation, copied).holder == "box"
    assert db.get(Installation, box_held).holder == "box"
    # Only the token this box minted for its own row stays; the org minted the other two.
    assert [t.installation_id for t in db.scalars(select(InstallationToken))] == [box_held]
    assert console.rows.get(org_only) is not None  # the org's record stays


# ---- the Linear link on the record (GRPH-2881, P136 "Linear on the record", part 5) ---------

LINEAR_TOKEN = "lin_oauth_LINEAR_TOKEN_MUST_NOT_LEAK_9c2d"  # nosec B105 — a test value


@pytest.fixture()
def linear_linked(db, linked, monkeypatch):
    """This box completed Linear OAuth, and project App is linked to one Linear team. Any
    call to Linear fails the test: seating and publishing read only what the box stored."""
    from app.models import Organization, TrackerLink
    from app.services import linear

    def _no_linear(*args, **kwargs):
        raise AssertionError("publishing the Linear row must not call Linear")

    monkeypatch.setattr(linear.LinearClient, "graphql", _no_linear)
    db.add(Organization(id="org_lin", name="Lin Org"))
    db.add(TrackerLink(id="trl_lin", org_id="org_lin", project_id="local-app",
                       tracker_kind="linear", tracker_team_id="team-eng",
                       tracker_team_name="Eng"))
    db.commit()
    linear.link_integration(db, access_token=LINEAR_TOKEN, workspace_id="ws-acme",
                            workspace_name="Acme")
    db.expire_all()
    return linear


def _linear_row(db):
    return db.scalars(select(Installation).where(Installation.connector == "linear")).one()


def test_linking_linear_stores_no_row_and_publishing_seats_workspace_teams_and_fingerprint(
        db, linear_linked):
    # Linking is not publishing: the page shows the link as a derived row, nothing is stored.
    assert db.scalars(select(Installation)).all() == []
    row = linear_linked.seat_installation(db)
    db.commit()
    db.expire_all()
    row = _linear_row(db)
    assert (row.shelf, row.holder, row.holder_deployment_id) == ("tracker", "box", "dep_this")
    assert row.account_label == "Acme"
    assert row.permissions == list(linear_linked.TRACKER_PERMISSIONS)
    assert row.key_fingerprint == linear_linked.token_fingerprint(linear_linked.get_integration(db))
    assert LINEAR_TOKEN not in row.key_fingerprint
    assert [(g.project_id, g.repo_url) for g in row.grants] == [
        ("local-app", "linear.app/ws-acme/team-eng")]
    assert row.base_hash is None


def test_publishing_the_linear_catalog_adds_no_credential_on_the_console(
        client, auth, db, console, linear_linked, monkeypatch):
    from app.models import Credential

    console.install(monkeypatch)
    credentials_before = db.query(Credential).count()

    pub = client.post(f"{BASE}/linear/publish", headers=auth)

    assert pub.status_code == 200, pub.text
    assert pub.json()["result"]["status"] == "published"
    ins_id = pub.json()["result"]["id"]
    # One catalog POST, no credential call: the console holds no secret for the row.
    assert [(r["method"], r["path"]) for r in console.requests] == [("POST", PATH)]
    assert console.calls("POST", "/credential") == []
    assert console.secrets == {}
    sent = console.requests[0]["body"]
    assert not any(k in sent for k in SECRET_FIELDS)
    assert LINEAR_TOKEN not in json.dumps(console.requests)
    assert (sent["connector"], sent["shelf"], sent["account"]) == ("linear", "tracker", "Acme")
    assert sent["grants"] == [{"project": "prj_1", "repo": "linear.app/ws-acme/team-eng"}]
    assert sent["fingerprint"] == linear_linked.token_fingerprint(linear_linked.get_integration(db))
    assert sent["holder"] == "box" and sent["holder_deployment"] == "dep_this"
    assert console.rows[ins_id]["holder"] == "box"
    assert console.rows[ins_id]["fingerprint"] is None  # the org holds no Linear secret
    # Nor on this box: publishing writes no credential row, and the token stays where it was.
    db.expire_all()
    assert db.query(Credential).count() == credentials_before
    assert linear_linked.get_integration(db).token_set
    assert LINEAR_TOKEN not in pub.text
    tracker = pub.json()["shelves"]["tracker"]
    assert [r["id"] for r in tracker] == [ins_id] and tracker[0]["base_hash"]

    again = client.post(f"{BASE}/linear/publish", headers=auth)
    assert again.json()["result"]["status"] == "unchanged"
    assert console.calls("POST", "/credential") == []


def test_publishing_linear_with_no_link_is_refused_and_sends_nothing(
        client, auth, db, console, linked, monkeypatch):
    console.install(monkeypatch)
    out = client.post(f"{BASE}/linear/publish", headers=auth)
    assert out.status_code == 200
    assert out.json()["result"]["reason"] == "linear_not_linked"
    assert console.requests == []
    assert db.scalars(select(Installation)).all() == []


def test_unlinking_linear_takes_an_unpublished_seat_and_keeps_a_published_row(
        db, console, linear_linked):
    linear_linked.seat_installation(db)
    db.commit()
    linear_linked.unlink_integration(db)
    db.expire_all()
    assert db.scalars(select(Installation)).all() == []

    linear_linked.link_integration(db, access_token=LINEAR_TOKEN, workspace_id="ws-acme",
                                   workspace_name="Acme")
    linear_linked.seat_installation(db)
    db.commit()
    out = _publish(db, console, _linear_row(db).id)
    assert out.status == "published"
    linear_linked.unlink_integration(db)
    db.expire_all()
    row = db.get(Installation, out.id)
    assert row is not None and row.key_fingerprint is None  # the catalog retires it


# ---- a deployment that does not hold the Linear token (GRPH-2882, P136 part 7) --------------


@pytest.fixture()
def linear_held_elsewhere(db, linked, monkeypatch):
    """This box pulled the `linear` catalog row another deployment published, and holds no
    Linear link of its own. Any call to Linear fails the test."""
    from app.services import linear

    def _no_linear(*args, **kwargs):
        raise AssertionError("a deployment that does not hold the token must not call Linear")

    monkeypatch.setattr(linear.LinearClient, "graphql", _no_linear)
    db.add(Installation(id="ins_lin", connector="linear", shelf="tracker", account_label="Acme",
                        permissions=list(linear.TRACKER_PERMISSIONS), holder="box",
                        holder_deployment_id="dep_other", key_fingerprint="sha256:00ff00ff00ff00ff",
                        base_hash="h_lin"))
    db.commit()
    return linear


def test_the_linear_row_held_elsewhere_names_the_holder_and_offers_no_action(
        client, auth, db, console, linear_held_elsewhere, monkeypatch):
    console.install(monkeypatch)
    page = client.get(BASE, headers=auth)
    assert page.status_code == 200
    rows = page.json()["shelves"]["tracker"]
    assert [r["id"] for r in rows] == ["ins_lin"]
    row = rows[0]
    assert row["read_only"] is True
    assert row["actions"] == []
    assert row["held_elsewhere"]["reason"] == "linear_held_elsewhere"
    assert row["held_elsewhere"]["deployment_id"] == "dep_other"
    assert "dep_other" in row["held_elsewhere"]["detail"]
    assert console.requests == []


def test_every_action_on_a_linear_row_held_elsewhere_is_refused_with_no_call(
        client, auth, db, console, linear_held_elsewhere, monkeypatch):
    console.install(monkeypatch)
    for out in (client.post(f"{BASE}/ins_lin/publish", headers=auth),
                client.post(f"{BASE}/linear/publish", headers=auth),
                client.delete(f"{BASE}/ins_lin/publish", headers=auth)):
        assert out.status_code == 200, out.text
        result = out.json()["result"]
        assert (result["status"], result["reason"]) == ("refused", "linear_held_elsewhere")
        assert "dep_other" in result["detail"]
    tok = sync.installation_token(db, installation_id="ins_lin", repo="linear.app/ws/team",
                                  transport=console.transport())
    assert (tok.status, tok.reason) == ("refused", "linear_held_elsewhere")
    tok = sync.forge_token(db, installation_id="ins_lin", repo="linear.app/ws/team",
                           transport=console.transport())
    assert (tok.status, tok.reason) == ("refused", "linear_held_elsewhere")
    assert console.requests == []
    row = db.get(Installation, "ins_lin")
    db.refresh(row)
    assert (row.holder_deployment_id, row.base_hash) == ("dep_other", "h_lin")


def test_a_deployment_without_the_token_makes_no_linear_call(db, linear_held_elsewhere):
    linear = linear_held_elsewhere
    with pytest.raises(linear.LinearError, match="dep_other"):
        linear.get_client(db)


def test_the_linear_row_this_box_holds_is_not_read_only(db, console, linear_linked):
    linear_linked.seat_installation(db)
    db.commit()
    view = sync.catalog_view(db)["shelves"]["tracker"]
    assert len(view) == 1
    assert view[0]["read_only"] is False
    assert "held_elsewhere" not in view[0]
    assert linear_linked.holding_deployment(db, _linear_row(db)) is None


# ---- losing the box that completed OAuth (GRPH-2883, P136 part 8) ---------------------------


def test_a_new_linear_oauth_on_another_box_makes_it_the_holder_and_keeps_mirrored_rows(
        client, auth, db, console, linear_held_elsewhere, monkeypatch):
    """The box that held the token is gone. The org holds no backup, so recovery is a new
    OAuth here: this box becomes the holder, the mirrored rows stay, and the old catalog row
    stays read-only for a person to remove on the console."""
    from app.models import Organization, TrackerLink, TrackerMirror

    linear = linear_held_elsewhere
    console.install(monkeypatch)
    db.add(Organization(id="org_lin", name="Lin Org"))
    db.add(TrackerLink(id="trl_lin", org_id="org_lin", project_id="local-app",
                       tracker_kind="linear", tracker_team_id="team-eng",
                       tracker_team_name="Eng"))
    db.add(TrackerMirror(issue_id="iss_1", link_id="trl_lin", identifier="ENG-1",
                         title="Mirrored before the box was lost"))
    db.commit()

    linear.link_integration(db, access_token=LINEAR_TOKEN, workspace_id="ws-acme",
                            workspace_name="Acme")
    db.expire_all()

    # This box holds the token now: its own row stands on the shelf beside the old one.
    rows = {r["id"]: r for r in client.get(BASE, headers=auth).json()["shelves"]["tracker"]}
    assert rows["ins_lin"]["read_only"] is True
    assert rows["ins_lin"]["held_elsewhere"]["deployment_id"] == "dep_other"
    mine = [r for r in rows.values() if r["id"] != "ins_lin"]
    assert len(mine) == 1
    assert (mine[0]["holder"], mine[0]["holder_deployment_id"]) == ("box", "dep_this")
    assert mine[0]["read_only"] is False and "held_elsewhere" not in mine[0]
    linear.get_client(db).close()  # the token is this box's: no held-elsewhere refusal

    # Publishing seats this box's own row; the old row is not taken over or deleted here.
    pub = client.post(f"{BASE}/linear/publish", headers=auth)
    assert pub.status_code == 200, pub.text
    assert pub.json()["result"]["status"] == "published"
    new_id = pub.json()["result"]["id"]
    assert new_id != "ins_lin"
    assert console.rows[new_id]["holder_deployment"] == "dep_this"
    db.expire_all()
    new = db.get(Installation, new_id)
    assert (new.holder, new.holder_deployment_id) == ("box", "dep_this")
    assert linear.holding_deployment(db, new) is None
    old = db.get(Installation, "ins_lin")
    assert (old.holder_deployment_id, old.base_hash) == ("dep_other", "h_lin")
    assert all(r["path"] != f"{PATH}/ins_lin" for r in console.requests)

    # Mirrored rows stay as they were.
    mirror = db.get(TrackerMirror, "iss_1")
    assert mirror is not None and mirror.title == "Mirrored before the box was lost"
