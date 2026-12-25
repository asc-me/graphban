"""GRPH-1517 (P67 §6 L2/L6): the deployment link on the box.

`link/start` and `link/poll` relay the console's device-code API (GBC-77); the 0194 migration
turns a key link into a deployment link with `legacy_key` set and one mapped project; and
`GET /api/sync/status` reports the link with `legacy`, never the token or the key.

The console is faked at `httpx.post`, the one call `services.link_device` makes. A fake that
records nothing is the proof that the migration made no network call.
"""
import importlib.util
import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.db import SessionLocal, engine
from app.models import (
    CodeSyncState,
    Installation,
    InstallationToken,
    Project,
    SyncLink,
    SyncProject,
    utcnow,
)
from app.security import secrets as secret_store
from app.services import projects as projects_svc

KEY = "gb_sync_ab12cdef0123456789secretsecret"
KEY_ID = "gb_sync_ab12"
TOKEN = "gb_dep_tokensecretTOKENSECRET"
DEVICE_CODE = "dev-code-SECRET-1"
CONSOLE = "https://console.example"


class Console:
    """The console's two device-code endpoints. `poll_answer` is (status_code, json) or an
    exception to raise."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.start_answer = (200, {"device_code": DEVICE_CODE, "user_code": "ABCD-EFGH",
                                   "verification_url": f"{CONSOLE}/link",
                                   "expires_at": "2030-01-01T00:00:00Z", "interval": 5})
        self.poll_answer = (200, {"status": "pending"})

    def __call__(self, url, json=None, timeout=None, **kw):
        self.calls.append((url, json))
        answer = self.start_answer if url.endswith("/device/start") else self.poll_answer
        if isinstance(answer, Exception):
            raise answer
        code, body = answer
        return httpx.Response(code, json=body, request=httpx.Request("POST", url))

    def bodies(self, suffix):
        return [b for u, b in self.calls if u.endswith(suffix)]


def _no_answer(url, **kw):
    raise httpx.ConnectError("console.example does not answer GETs in this test",
                             request=httpx.Request("GET", url))


@pytest.fixture()
def console(monkeypatch):
    c = Console()
    monkeypatch.setattr(httpx, "post", c)
    # The console here answers POSTs only. A GET (the projects read a push makes to fill a
    # missing tag) is an unreachable console, never a real lookup of console.example
    # (GRPH-2387).
    monkeypatch.setattr(httpx, "get", _no_answer)
    return c


def _migration():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0194_sync_link_deployment.py"
    spec = importlib.util.spec_from_file_location("mig_0194", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _key_link(client, auth):
    """A pre-0194 key link, as `POST /api/sync/link` saved it."""
    r = client.post("/api/sync/link", json={"cloud_url": "console.example", "api_key": KEY},
                    headers=auth)
    assert r.status_code == 200, r.text


def _migrate():
    with engine.begin() as conn:
        return _migration().migrate_key_links(conn)


def _status(client, auth):
    r = client.get("/api/sync/status", headers=auth)
    assert r.status_code == 200, r.text
    return r


def _start(client, auth, **body):
    return client.post("/api/sync/link/start", json={"label": "box", "console_url": CONSOLE,
                                                     **body}, headers=auth)


def _poll(client, auth):
    return client.get("/api/sync/link/poll", headers=auth)


def _assert_no_secrets(*responses):
    for r in responses:
        for secret in (TOKEN, KEY, DEVICE_CODE):
            assert secret not in r.text, f"{secret!r} leaked in {r.request.url}"


def _link_row() -> dict:
    with SessionLocal() as db:
        link = db.get(SyncLink, "instance")
        if link is None:
            return {}
        return {c: getattr(link, c) for c in (
            "cloud_url", "api_key_enc", "org", "console_url", "linked_email", "token_enc",
            "legacy_key", "linked_at")}


def _pending_enc() -> str:
    with SessionLocal() as db:
        link = db.get(SyncLink, "instance")
        return link.pending_device_enc if link is not None else ""


def _mapped() -> set[str]:
    with SessionLocal() as db:
        return {m.local_project_id for m in db.query(SyncProject).all()}


# ---- the migration (L6) ------------------------------------------------------------------

def test_the_migration_makes_a_key_link_a_legacy_link_with_one_project_and_no_network(
        client, auth, console):
    _key_link(client, auth)
    assert _migrate() == 1
    assert console.calls == []  # the migration never calls the console
    assert _mapped() == {"core"}  # nothing pushed yet: the push default
    s = _status(client, auth)
    body = s.json()
    assert body["legacy"] is True and body["signed_in"] is False and body["state"] == "ok"
    core = next(p for p in body["projects"] if p["project_id"] == "core")
    assert core["mapped"] is True and core["last_push_result"] is None  # pending
    others = [p for p in body["projects"] if p["project_id"] != "core"]
    assert all(p["mapped"] is False for p in others)
    _assert_no_secrets(s)
    # Idempotent: a second run migrates nothing and adds no mapping.
    assert _migrate() == 0 and _mapped() == {"core"}


def test_the_migration_maps_the_project_the_key_last_pushed(client, auth, console):
    _key_link(client, auth)
    with SessionLocal() as db:
        db.add(Project(id="side", name="Side", tag="SIDE"))
        db.flush()
        now = utcnow()
        db.add(CodeSyncState(project_id="core", manifest={}, last_synced_at=now - timedelta(days=1)))
        db.add(CodeSyncState(project_id="side", manifest={}, last_synced_at=now))
        db.commit()
    _migrate()
    assert _mapped() == {"side"}


def test_the_migration_leaves_an_unlinked_box_alone(client, auth):
    assert _migrate() == 0
    assert _mapped() == set()
    assert _status(client, auth).json()["legacy"] is False


# ---- start -------------------------------------------------------------------------------

def test_start_returns_the_code_and_sends_no_legacy_key_id_without_a_legacy_key(
        client, auth, console):
    r = _start(client, auth)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "started" and out["user_code"] == "ABCD-EFGH"
    assert out["verification_url"] == f"{CONSOLE}/link" and out["expires_at"]
    (body,) = console.bodies("/device/start")
    assert body["label"] == "box" and "host" in body
    assert "legacy_key_id" not in body
    _assert_no_secrets(r)
    assert _link_row()["token_enc"] == ""  # start writes no link


def test_start_on_a_legacy_link_sends_the_keys_public_prefix_and_never_the_secret(
        client, auth, console):
    _key_link(client, auth)
    _migrate()
    r = _start(client, auth)
    assert r.status_code == 200, r.text
    (body,) = console.bodies("/device/start")
    assert body["legacy_key_id"] == KEY_ID
    assert KEY not in json.dumps(body)
    _assert_no_secrets(r)


def test_a_console_that_does_not_answer_start_is_unknown(client, auth, console):
    console.start_answer = httpx.ConnectError("refused")
    r = _start(client, auth)
    assert r.status_code == 200 and r.json()["status"] == "unknown"
    console.start_answer = (503, {"detail": "down"})
    assert _start(client, auth).json()["status"] == "unknown"


def test_start_without_a_console_url_is_422(client, auth, console):
    r = client.post("/api/sync/link/start", json={}, headers=auth)
    assert r.status_code == 422
    assert console.calls == []


# ---- poll --------------------------------------------------------------------------------

def test_approval_stores_the_token_and_clears_the_legacy_key(client, auth, console):
    _key_link(client, auth)
    _migrate()
    s1 = _start(client, auth)
    console.poll_answer = (200, {"status": "pending"})
    p1 = _poll(client, auth)
    assert p1.json() == {"status": "pending"}
    assert _link_row()["legacy_key"] != ""  # pending writes nothing

    console.poll_answer = (200, {"status": "approved", "org": {"id": "o1", "name": "Acme"},
                                 "email": "eng@acme.dev", "token": TOKEN,
                                 "legacy_project_id": "cloud-alpha"})
    p2 = _poll(client, auth)
    assert p2.status_code == 200
    assert p2.json() == {"status": "approved", "org": "Acme", "email": "eng@acme.dev"}
    assert console.bodies("/device/poll")[-1] == {"device_code": DEVICE_CODE}

    row = _link_row()
    assert row["token_enc"] and row["legacy_key"] == ""
    assert row["org"] == "Acme" and row["linked_email"] == "eng@acme.dev"
    assert row["console_url"] == CONSOLE and row["linked_at"] is not None

    s = _status(client, auth)
    body = s.json()
    assert body["legacy"] is False and body["signed_in"] is True and body["state"] == "ok"
    assert body["org"] == "Acme" and body["linked_email"] == "eng@acme.dev"
    assert body["sign_in_pending"] is False
    assert _mapped() == {"core"}  # the mapping survives sign-in
    _assert_no_secrets(s1, p1, p2, s)

    # The sign-in is spent: polling again has nothing in flight.
    assert _poll(client, auth).status_code == 404


def test_the_token_is_encrypted_at_rest_when_a_key_is_configured(client, auth, console,
                                                                 monkeypatch):
    from app.config import settings
    from app.security import secrets

    monkeypatch.setattr(settings, "secret_encryption_key", "k" * 32)
    secrets._fernet.cache_clear()
    try:
        _start(client, auth)
        console.poll_answer = (200, {"status": "approved", "org": {"id": "o", "name": "O"},
                                     "email": "e@o.dev", "token": TOKEN})
        assert _poll(client, auth).json()["status"] == "approved"
        stored = _link_row()["token_enc"]
        assert TOKEN not in stored and secrets.decrypt(stored) == TOKEN
    finally:
        secrets._fernet.cache_clear()


@pytest.mark.parametrize("reason", ["declined", "expired", "not_member", "no_seat"])
def test_each_refusal_says_which_and_stores_nothing(client, auth, console, reason):
    _key_link(client, auth)
    _migrate()
    _start(client, auth)
    before = _link_row()
    console.poll_answer = (200, {"status": "refused", "reason": reason})
    r = _poll(client, auth)
    assert r.json() == {"status": "refused", "reason": reason}
    assert _link_row() == before
    status = _status(client, auth).json()
    assert status["legacy"] is True
    # The dead code is no longer in flight (GRPH-1557): the pending secret is gone and a
    # second poll has nothing to ask about.
    assert status["sign_in_pending"] is False
    assert _pending_enc() == ""
    assert _poll(client, auth).status_code == 404
    _assert_no_secrets(r)


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("connection refused"),
    httpx.ReadTimeout("timed out"),
    (500, {"detail": "boom"}),
    (502, {"detail": "bad gateway"}),
    (503, {"status": "refused", "reason": "declined"}),  # a 5xx body is not an answer
    (200, {"status": "refused", "reason": "something_new"}),
    (200, {"status": "approved", "org": {"name": "Acme"}, "email": "e@a.dev"}),  # no token
    (200, {"status": "weird"}),
    (400, {"detail": "bad request"}),
])
def test_no_answer_is_unknown_never_refused_and_stores_nothing(client, auth, console, answer):
    _start(client, auth)
    before = _link_row()
    console.poll_answer = answer
    r = _poll(client, auth)
    assert r.status_code == 200
    out = r.json()
    assert out["status"] == "unknown", out
    assert out["reason"]
    assert _link_row() == before
    assert _status(client, auth).json()["sign_in_pending"] is True  # still in flight


def test_a_code_the_console_does_not_know_is_refused_expired(client, auth, console):
    _start(client, auth)
    console.poll_answer = (404, {"detail": "unknown_code"})
    assert _poll(client, auth).json() == {"status": "refused", "reason": "expired"}
    assert _status(client, auth).json()["sign_in_pending"] is False


def test_poll_with_no_sign_in_in_flight_is_404(client, auth, console):
    assert _poll(client, auth).status_code == 404
    assert console.calls == []


# ---- who may sign in ---------------------------------------------------------------------

def _login(client, email):
    r = client.post("/api/auth/login", json={"email": email, "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_a_non_admin_is_refused_on_start_and_poll(client, auth, console):
    ops = _login(client, "ops@ascme-labs.com")  # seeded `member` on every project
    r = _start(client, ops)
    assert r.status_code == 403 and r.json()["rule_id"] == "sync.link_needs_box_admin"
    _start(client, auth)  # an admin's sign-in in flight
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Evil"}, "email": "x@y",
                                 "token": TOKEN})
    r = _poll(client, ops)
    assert r.status_code == 403 and r.json()["rule_id"] == "sync.link_needs_box_admin"
    assert len(console.bodies("/device/start")) == 1 and console.bodies("/device/poll") == []
    assert _link_row()["token_enc"] == ""


# ---- status and unlink -------------------------------------------------------------------

def _set_push(project_id, result, reason=None):
    with SessionLocal() as db:
        m = db.get(SyncProject, project_id)
        m.last_push_at, m.last_push_result, m.last_push_reason = utcnow(), result, reason
        db.commit()


def test_status_reports_each_mapped_projects_last_result_and_the_links_state(
        client, auth, console):
    _key_link(client, auth)
    _migrate()
    _set_push("core", "ok")
    body = _status(client, auth).json()
    core = next(p for p in body["projects"] if p["project_id"] == "core")
    assert core["last_push_result"] == "ok" and core["last_push_at"] and body["state"] == "ok"
    # One project's refusal is that project's, not the link's (L5)...
    _set_push("core", "refused", "no_access")
    body = _status(client, auth).json()
    assert body["state"] == "ok"
    assert next(p for p in body["projects"] if p["project_id"] == "core")[
        "last_push_reason"] == "no_access"
    # ...a refused seat refuses the link, and no answer is unknown, not refused.
    _set_push("core", "refused", "seat_removed")
    assert _status(client, auth).json()["state"] == "refused"
    _set_push("core", "unknown", "timeout")
    assert _status(client, auth).json()["state"] == "unknown"


def test_unlink_deletes_the_token_and_the_mappings(client, auth, console):
    _key_link(client, auth)
    _migrate()
    _start(client, auth)
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Acme"},
                                 "email": "e@a.dev", "token": TOKEN})
    _poll(client, auth)
    r = client.delete("/api/sync/link", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["linked"] is False and body["signed_in"] is False and body["state"] is None
    row = _link_row()
    assert row["token_enc"] == "" and row["legacy_key"] == ""
    assert _mapped() == set()



def test_unlink_drops_org_held_rows_and_their_tokens_and_keeps_a_held_or_kept_key(
        client, auth, console):
    """PRD GRPH-P136 part 9: unlinking leaves the org's record where it is; this box drops
    org-minted tokens and keeps a key only when it is the holder or `local_copy` is set.
    Sabotage: drop the release call from `unlink_instance` and every assert below fails."""
    _key_link(client, auth)
    with SessionLocal() as db:
        ids = {}
        for name, holder, copy in (("org", "org", False), ("copy", "org", True),
                                   ("mine", "box", False)):
            inst = projects_svc.save_installation(
                db, connector="github", shelf="forge", account_label=name, holder=holder,
                holder_deployment_id=None if holder == "org" else "dep_this",
                key_fingerprint="fp" if holder == "org" else None, local_copy=copy)
            inst.base_hash = f"h_{name}"
            db.flush()
            ids[name] = inst.id
            db.add(InstallationToken(installation_id=inst.id, repo="github.com/acme/app",
                                     token=secret_store.encrypt("tok"),
                                     expires_at=utcnow() + timedelta(minutes=5)))
        db.commit()

    assert client.delete("/api/sync/link", headers=auth).status_code == 200

    with SessionLocal() as db:
        assert db.get(Installation, ids["org"]) is None
        copied = db.get(Installation, ids["copy"])
        assert copied.holder == "box" and not copied.local_copy
        assert db.get(Installation, ids["mine"]).holder == "box"
        assert [t.installation_id for t in db.query(InstallationToken).all()] == [ids["mine"]]

def _cloud_ids() -> dict[str, str]:
    with SessionLocal() as db:
        return {m.local_project_id: m.cloud_project_id for m in db.query(SyncProject).all()}


def test_sign_in_on_a_migrated_key_link_fills_the_pinned_project(client, auth, console):
    _key_link(client, auth)
    _migrate()
    assert _cloud_ids() == {"core": ""}
    _start(client, auth)
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Acme"}, "email": "e@a.dev",
                                 "token": TOKEN, "legacy_project_id": "cloud-alpha"})
    assert _poll(client, auth).json()["status"] == "approved"
    assert _cloud_ids() == {"core": "cloud-alpha"}  # sabotage: drop the fill and this is ""


def test_sign_in_without_the_keys_project_leaves_the_row_unmapped(client, auth, console):
    _key_link(client, auth)
    _migrate()
    _start(client, auth)
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Acme"}, "email": "e@a.dev",
                                 "token": TOKEN})
    assert _poll(client, auth).json()["status"] == "approved"
    assert _cloud_ids() == {}


NO_PROJECT = "X-Cloud-Project is required with a deployment token."


def _push_after_sign_in(client, auth, console, monkeypatch) -> dict:
    """Migrated key link pinned to `core` → sign in (the console reports the key's project
    `cloud-alpha`) → push, against a console that keys the push on `X-Cloud-Project`: a token
    push naming cloud-alpha is a 200, a token push naming nothing is the console's 422."""
    _key_link(client, auth)
    _migrate()
    _start(client, auth)
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Acme"}, "email": "e@a.dev",
                                 "token": TOKEN, "legacy_project_id": "cloud-alpha"})
    assert _poll(client, auth).json()["status"] == "approved"

    pushes: list[dict] = []

    def push_console(url, json=None, headers=None, timeout=None, **kw):
        headers = dict(headers or {})
        pushes.append(headers)
        req = httpx.Request("POST", url)
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"reason": "invalid_token"}, request=req)
        if headers.get("X-Cloud-Project") == "cloud-alpha":
            return httpx.Response(200, json={"pushed": 0, "edges": 0}, request=req)
        return httpx.Response(422, json={"detail": NO_PROJECT}, request=req)

    monkeypatch.setattr(httpx, "post", push_console)
    r = client.post("/api/sync/push", headers=auth, json={})
    assert r.status_code == 200, r.text
    assert pushes, "the push never contacted the console"
    out = {p["project_id"]: p for p in r.json()["projects"]}
    with SessionLocal() as db:
        row = db.get(SyncProject, "core")
        stored = (row.cloud_project_id, row.last_push_result, row.last_push_reason) if row else None
    return {"out": out, "stored": stored, "pushes": pushes}


def test_after_sign_in_on_a_migrated_key_link_the_next_push_is_done_to_cloud_alpha(
        client, auth, console, monkeypatch):
    got = _push_after_sign_in(client, auth, console, monkeypatch)
    assert got["out"]["core"]["status"] == "done"
    assert got["stored"] == ("cloud-alpha", "ok", None)
    assert all(h.get("X-Cloud-Project") == "cloud-alpha" for h in got["pushes"])
    assert all("X-API-Key" not in h for h in got["pushes"])  # the key is gone; the token pushes


def test_sabotage_guard_without_the_fill_the_push_is_the_consoles_422(
        client, auth, console, monkeypatch):
    """The fill removed: the row keeps `cloud_project_id = ''`, the push names no project and
    the console's 422 lands on the row — the failure GRPH-1556 was filed for. Proves the test
    above can fail."""
    from app.services import link_device
    monkeypatch.setattr(link_device, "fill_legacy_projects", lambda db, cloud_project_id: None)
    got = _push_after_sign_in(client, auth, console, monkeypatch)
    assert got["out"]["core"]["status"] == "refused"
    assert got["stored"][0] == ""
    assert got["stored"][1] == "refused" and NO_PROJECT in (got["stored"][2] or "")
    assert all("X-Cloud-Project" not in h for h in got["pushes"])


# ---- resuming a sign-in in flight (GRPH-1575) --------------------------------------------

def test_status_carries_the_code_in_flight_for_a_box_admin_and_never_the_device_code(
        client, auth, console):
    assert _status(client, auth).json()["pending_sign_in"] is None
    _start(client, auth)
    s = _status(client, auth)
    body = s.json()
    assert body["sign_in_pending"] is True
    assert body["pending_sign_in"] == {
        "console_url": CONSOLE, "user_code": "ABCD-EFGH", "verification_url": f"{CONSOLE}/link",
        "expires_at": "2030-01-01T00:00:00Z", "interval": 5}
    _assert_no_secrets(s)
    # A member cannot approve it, so a member is not shown the code.
    ops = _login(client, "ops@ascme-labs.com")
    assert _status(client, ops).json()["pending_sign_in"] is None
    # Approved while no tab was open: the first poll completes it and the code is gone.
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Acme"},
                                 "email": "eng@acme.dev", "token": TOKEN})
    assert _poll(client, auth).json()["status"] == "approved"
    body = _status(client, auth).json()
    assert body["signed_in"] is True and body["pending_sign_in"] is None


# ---- re-sign-in revoke (GRPH-1576, GBC-88) -----------------------------------------------

DEP_OLD = "dep-old-1"
DEP_NEW = "dep-new-2"
TOKEN_NEW = "gb_dep_newtokenNEWTOKEN"


def _sign_in(client, auth, console, token, deployment_id):
    _start(client, auth)
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Acme"},
                                 "email": "e@a.dev", "token": token,
                                 "deployment_id": deployment_id})
    assert _poll(client, auth).json()["status"] == "approved"


def _deployment_id() -> str:
    with SessionLocal() as db:
        return db.get(SyncLink, "instance").deployment_id


def test_a_box_with_no_deployment_token_omits_previous_deployment_id(client, auth, console):
    _start(client, auth)
    (body,) = console.bodies("/device/start")
    assert "previous_deployment_id" not in body


def test_a_box_holding_a_token_sends_its_deployment_on_start(client, auth, console):
    _sign_in(client, auth, console, TOKEN, DEP_OLD)
    assert _deployment_id() == DEP_OLD
    r = _start(client, auth)
    assert r.json()["status"] == "started"
    assert console.bodies("/device/start")[-1]["previous_deployment_id"] == DEP_OLD
    _assert_no_secrets(r)


def test_re_sign_in_replaces_the_deployment_and_the_next_start_names_the_new_one(
        client, auth, console):
    _sign_in(client, auth, console, TOKEN, DEP_OLD)
    _sign_in(client, auth, console, TOKEN_NEW, DEP_NEW)
    assert console.bodies("/device/start")[-1]["previous_deployment_id"] == DEP_OLD
    assert _deployment_id() == DEP_NEW
    _start(client, auth)
    assert console.bodies("/device/start")[-1]["previous_deployment_id"] == DEP_NEW


def test_an_approval_without_a_deployment_id_drops_the_old_one(client, auth, console):
    """A console that predates GBC-88 says nothing: the old id would name a deployment the new
    token is not, so it is dropped and the next start omits the field."""
    _sign_in(client, auth, console, TOKEN, DEP_OLD)
    _start(client, auth)
    console.poll_answer = (200, {"status": "approved", "org": {"name": "Acme"},
                                 "email": "e@a.dev", "token": TOKEN_NEW})
    assert _poll(client, auth).json()["status"] == "approved"
    assert _deployment_id() == ""
    _start(client, auth)
    assert "previous_deployment_id" not in console.bodies("/device/start")[-1]


def test_unlink_forgets_the_deployment(client, auth, console):
    _sign_in(client, auth, console, TOKEN, DEP_OLD)
    assert client.delete("/api/sync/link", headers=auth).status_code == 200
    assert _deployment_id() == ""
    _start(client, auth)
    assert "previous_deployment_id" not in console.bodies("/device/start")[-1]


def test_after_re_sign_in_the_new_token_pushes_and_the_old_one_is_refused(
        client, auth, console, monkeypatch):
    """The console revokes DEP_OLD when it approves the re-sign-in: its token is then 401
    token_revoked. The box must push with the new token, never the old one."""
    client.post("/api/projects", json={"name": "Core", "id": "core"}, headers=auth)
    _sign_in(client, auth, console, TOKEN, DEP_OLD)
    with SessionLocal() as db:
        db.merge(SyncProject(local_project_id="core", cloud_project_id="cloud-alpha"))
        db.commit()
    _sign_in(client, auth, console, TOKEN_NEW, DEP_NEW)
    revoked = console.bodies("/device/start")[-1]["previous_deployment_id"]
    assert revoked == DEP_OLD

    auths: list[str] = []

    def push_console(url, json=None, headers=None, timeout=None, **kw):
        bearer = dict(headers or {}).get("Authorization", "")
        auths.append(bearer)
        req = httpx.Request("POST", url)
        if bearer == f"Bearer {TOKEN}":
            return httpx.Response(401, json={"reason": "token_revoked"}, request=req)
        if bearer == f"Bearer {TOKEN_NEW}":
            return httpx.Response(200, json={"pushed": 0, "edges": 0}, request=req)
        return httpx.Response(401, json={"reason": "invalid_token"}, request=req)

    monkeypatch.setattr(httpx, "post", push_console)
    r = client.post("/api/sync/push", headers=auth, json={})
    assert r.status_code == 200, r.text
    assert auths and set(auths) == {f"Bearer {TOKEN_NEW}"}
    out = {p["project_id"]: p for p in r.json()["projects"]}
    assert out["core"]["status"] == "done"
    assert _status(client, auth).json()["state"] == "ok"
