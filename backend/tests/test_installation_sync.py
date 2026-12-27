"""The installations catalog pull and the token pull (GRPH-2846, GRPH-P136 "The installation").

The wire is `docs/installations-contract.md`, and `Console` below answers as that file says.
Organised by the claim each group defends:

- `unknown` is not empty: a box that never pulled, and a box whose pull failed, say `unknown`
  with a reason and still list what they had;
- a snapshot is the catalog (an empty one is an empty shelf), a delta is only what changed (an
  empty one changes nothing), and one uninstall is one id in `removed`;
- `org_secret_missing` or `unknown_installation` on a token pull is the last token pull;
- the Settings routes are what a person reads, so the claims are asserted there too.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.config import settings
from app.db import SessionLocal
from app.models import Installation, InstallationCatalog, SyncLink, SyncProject
from app.security import secrets
from app.services import installation_sync as sync
from app.services import projects as svc

CONSOLE = "https://console.example"
TOKEN = "gb_dep_INSTALLATIONS_TOKEN_MUST_NOT_LEAK_51c2"
MINTED = "ghs_MINTED_TOKEN_MUST_NOT_LEAK_9d0e"
PATH = "/api/sync/installations"
BASE = "/api/settings/installations"


class Console:
    """The console's side of draft 1: a catalog with a revision, and what changed at each."""

    def __init__(self):
        self.revision = 0
        self.rows: dict[str, dict] = {}
        self.changes: list[tuple[int, str, str]] = []  # (revision, "set" | "del", id)
        self.forgotten_before = 0
        self.requests: list[dict] = []
        self.answer = None  # one-shot: an exception to raise or a response to send
        self.token_answer: tuple[int, dict] = (200, {
            "token": MINTED, "expires_at": "2026-12-24T15:00:00Z", "forge": "github"})

    def put(self, ins_id: str, **fields) -> dict:
        self.revision += 1
        row = {"id": ins_id, "shelf": "forge", "connector": "github", "account": "acme",
               "permissions": ["contents:write"], "grants": [], "holder": "org",
               "fingerprint": "SHA256:abc", "expiry": None, **fields,
               "base_hash": f"hash-{self.revision}"}
        self.rows[ins_id] = row
        self.changes.append((self.revision, "set", ins_id))
        return row

    def delete(self, ins_id: str) -> None:
        self.revision += 1
        del self.rows[ins_id]
        self.changes.append((self.revision, "del", ins_id))

    def gets(self) -> list[dict]:
        return [r for r in self.requests if r["method"] == "GET"]

    def token_calls(self) -> list[dict]:
        return [r for r in self.requests if r["path"].endswith("/token")]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def install(self, monkeypatch) -> "Console":
        """Route the service's own `httpx.Client` here, for a test that goes through a route."""
        real = httpx.Client

        def _client(*args, **kwargs):
            kwargs["transport"] = self.transport()
            return real(*args, **kwargs)

        monkeypatch.setattr(sync.httpx, "Client", _client)
        return self

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append({
            "method": request.method, "path": request.url.path,
            "params": dict(request.url.params),
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "body": json.loads(request.content) if request.content else None,
        })
        if self.answer is not None:
            answer, self.answer = self.answer, None
            if isinstance(answer, Exception):
                raise answer
            return answer
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "A sync credential is required."})
        if request.url.path.endswith("/token") and request.method == "POST":
            code, body = self.token_answer
            return httpx.Response(code, json=body)
        if request.url.path != PATH or request.method != "GET":
            return httpx.Response(404, json={"detail": "Not Found"})
        raw = request.url.params.get("since")
        if raw is None:
            return httpx.Response(200, json={"revision": self.revision, "mode": "snapshot",
                                             "installations": list(self.rows.values())})
        since = int(raw)
        if since > self.revision or since < self.forgotten_before:
            return httpx.Response(409, json={"detail": "unknown_revision",
                                             "revision": self.revision})
        after = [(kind, ins_id) for rev, kind, ins_id in self.changes if rev > since]
        removed = sorted({i for kind, i in after if kind == "del" and i not in self.rows})
        changed = sorted({i for kind, i in after if kind == "set" and i in self.rows})
        return httpx.Response(200, json={"revision": self.revision, "mode": "delta",
                                         "installations": [self.rows[i] for i in changed],
                                         "removed": removed})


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
    db.commit()


def _pull(db, console) -> dict:
    out = sync.pull_catalog(db, transport=console.transport())
    db.expire_all()
    return out


def _ids(view: dict, shelf: str = "forge") -> list[str]:
    return sorted(row["id"] for row in view["shelves"][shelf])


# ---- unknown is not empty -------------------------------------------------------------------


def test_a_box_that_never_pulled_is_unknown_and_not_an_empty_catalog(db):
    view = sync.catalog_view(db)
    assert view["catalog"]["state"] == "unknown"
    assert view["catalog"]["reason"] == sync.NEVER_PULLED
    assert view["catalog"]["pulled_at"] is None
    assert view["shelves"] == {"forge": [], "tracker": [], "destination": []}


def test_a_box_that_is_not_linked_is_unknown_and_makes_no_call(db, console):
    view = _pull(db, console)
    assert view["catalog"]["state"] == "unknown"
    assert "not linked" in view["catalog"]["reason"]
    assert console.requests == []


@pytest.mark.parametrize("answer,says", [
    (httpx.ConnectTimeout("timed out"), "could not reach the console: ConnectTimeout"),
    (httpx.Response(503, json={"detail": "The org was unreachable."}), "the console answered 503"),
    (httpx.Response(404, json={"detail": "Not Found"}), sync.NOT_SERVED),
    (httpx.Response(401, json={"detail": "token_revoked"}), "token_revoked"),
    (httpx.Response(200, content=b"<html>gateway</html>"), "malformed"),
    (httpx.Response(200, json={"revision": 9, "mode": "delta"}), "malformed"),
])
def test_a_failed_pull_is_unknown_names_why_and_keeps_the_last_catalog(
        db, console, linked, answer, says):
    console.put("ins_a")
    console.put("ins_b", connector="gitlab")
    assert _ids(_pull(db, console)) == ["ins_a", "ins_b"]

    console.answer = answer
    view = _pull(db, console)

    assert view["catalog"]["state"] == "unknown"
    assert says in view["catalog"]["reason"]
    assert view["catalog"]["failed_at"] is not None
    assert _ids(view) == ["ins_a", "ins_b"]  # not an empty shelf
    assert TOKEN not in json.dumps(view)


def test_a_pull_after_a_transport_failure_is_still_a_delta_and_known_again(db, console, linked):
    console.put("ins_a")
    _pull(db, console)
    console.answer = httpx.ReadTimeout("slow")
    _pull(db, console)

    view = _pull(db, console)

    assert console.gets()[-1]["params"] == {"since": "1"}
    assert view["catalog"] == {**view["catalog"], "state": "known", "reason": None,
                               "failed_at": None, "revision": 1}


# ---- snapshot and delta ---------------------------------------------------------------------


def test_the_first_pull_sends_no_since_and_the_snapshot_becomes_the_cache(db, console, linked):
    console.put("ins_a", grants=[{"project": "prj_1", "repo": "github.com/Acme/App",
                                  "reach": "reachable"}])
    view = _pull(db, console)

    sent = console.gets()[0]
    assert sent["params"] == {} and sent["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert view["catalog"]["state"] == "known" and view["catalog"]["revision"] == 1
    row = view["shelves"]["forge"][0]
    assert row["id"] == "ins_a" and row["account_label"] == "acme"
    assert row["key_fingerprint"] == "SHA256:abc" and row["base_hash"] == "hash-1"
    assert row["grants"] == [{"project_id": "prj_1", "repo_url": "github.com/acme/app",
                              "reach": "reachable"}]


def test_a_grant_names_this_boxes_project_when_the_console_project_is_mapped(
        db, console, linked):
    db.add(SyncProject(local_project_id="local-app", cloud_project_id="prj_1"))
    db.commit()
    console.put("ins_a", grants=[{"project": "prj_1", "repo": "github.com/acme/app"},
                                 {"project": "prj_elsewhere", "repo": "github.com/acme/web"}])
    view = _pull(db, console)

    assert view["shelves"]["forge"][0]["grants"] == [
        {"project_id": "local-app", "repo_url": "github.com/acme/app", "reach": "unknown"},
        {"project_id": "prj_elsewhere", "repo_url": "github.com/acme/web", "reach": "unknown"}]


def test_a_snapshot_with_no_installations_is_an_empty_shelf(db, console, linked):
    """The cache held two rows; the org now has none. A snapshot says so and the shelf is
    empty AND known — the answer a failed pull must never produce."""
    console.put("ins_a")
    console.put("ins_b")
    _pull(db, console)
    console.delete("ins_a")
    console.delete("ins_b")
    state = db.get(InstallationCatalog, sync.CATALOG_ID)
    state.revision = None  # the next pull is a snapshot
    db.commit()

    view = _pull(db, console)

    assert console.gets()[-1]["params"] == {}
    assert view["catalog"]["state"] == "known" and view["catalog"]["revision"] == 4
    assert view["shelves"]["forge"] == []
    assert db.query(Installation).count() == 0


def test_a_delta_at_the_current_revision_leaves_the_shelf_as_it_was(db, console, linked):
    console.put("ins_a")
    console.put("ins_b")
    _pull(db, console)

    view = _pull(db, console)

    assert console.gets()[-1]["params"] == {"since": "2"}
    assert view["catalog"]["state"] == "known" and view["catalog"]["revision"] == 2
    assert _ids(view) == ["ins_a", "ins_b"]


def test_one_uninstall_arrives_in_removed_and_the_rest_stay(db, console, linked):
    console.put("ins_a")
    console.put("ins_b")
    console.put("ins_c", shelf="tracker", connector="linear")
    _pull(db, console)
    console.delete("ins_b")

    view = _pull(db, console)

    assert console.gets()[-1]["params"] == {"since": "3"}
    assert _ids(view) == ["ins_a"] and _ids(view, "tracker") == ["ins_c"]
    assert view["catalog"]["revision"] == 4


def test_a_changed_row_arrives_whole_in_the_delta(db, console, linked):
    console.put("ins_a")
    console.put("ins_b")
    _pull(db, console)
    console.put("ins_a", account="acme-renamed")

    view = _pull(db, console)

    rows = {r["id"]: r for r in view["shelves"]["forge"]}
    assert rows["ins_a"]["account_label"] == "acme-renamed"
    assert rows["ins_a"]["base_hash"] == "hash-3" and rows["ins_b"]["base_hash"] == "hash-2"


def test_an_unknown_revision_discards_since_and_snapshots_in_the_same_pull(db, console, linked):
    console.put("ins_a")
    _pull(db, console)
    console.put("ins_b")
    console.delete("ins_a")
    console.forgotten_before = 3  # the console no longer remembers revision 1

    view = _pull(db, console)

    assert [g["params"] for g in console.gets()[-2:]] == [{"since": "1"}, {}]
    assert view["catalog"]["state"] == "known" and view["catalog"]["revision"] == 3
    assert _ids(view) == ["ins_b"]


def test_a_delta_that_moved_and_shows_nothing_is_not_applied_and_snapshots(db, console, linked):
    console.put("ins_a")
    _pull(db, console)
    console.put("ins_b")
    console.answer = httpx.Response(200, json={"revision": 2, "mode": "delta",
                                               "installations": [], "removed": []})

    view = _pull(db, console)

    assert [g["params"] for g in console.gets()[-2:]] == [{"since": "1"}, {}]
    assert _ids(view) == ["ins_a", "ins_b"] and view["catalog"]["revision"] == 2


# ---- the grill's pull answers, end to end (GRPH-2853) -----------------------------------------

def _fail_the_second_get(console, failure) -> None:
    """The first GET is answered as the console would; the snapshot asked right after it is
    lost in transit."""
    real, seen = console.handle, []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            seen.append(request)
            if len(seen) == 2:
                console.requests.append({"method": "GET", "path": request.url.path,
                                         "params": dict(request.url.params), "headers": {},
                                         "body": None})
                raise failure
        return real(request)

    console.handle = handle


def test_an_unknown_revision_whose_snapshot_is_lost_keeps_the_cache_and_snapshots_next(
        db, console, linked):
    """`unknown_revision` discards `since`, but a snapshot that never arrives is a failed
    pull, not an empty catalog: the shelf keeps what it had and says `unknown`."""
    console.put("ins_a")
    _pull(db, console)
    console.put("ins_b")
    console.delete("ins_a")
    console.forgotten_before = 3
    _fail_the_second_get(console, httpx.ReadTimeout("slow"))

    view = _pull(db, console)

    assert [g["params"] for g in console.gets()[-2:]] == [{"since": "1"}, {}]
    assert view["catalog"]["state"] == "unknown"
    assert view["catalog"]["revision"] is None
    assert _ids(view) == ["ins_a"]  # the last cache, not an empty shelf

    console.handle = Console.handle.__get__(console)
    view = _pull(db, console)

    # The next pull sends no `since`: the snapshot is the current catalog, nothing is replayed.
    assert console.gets()[-1]["params"] == {}
    assert view["catalog"]["state"] == "known" and view["catalog"]["revision"] == 3
    assert _ids(view) == ["ins_b"]


def test_an_unknown_revision_whose_snapshot_is_empty_is_an_empty_shelf(db, console, linked):
    console.put("ins_a")
    _pull(db, console)
    console.delete("ins_a")
    console.forgotten_before = 2

    view = _pull(db, console)

    assert [g["params"] for g in console.gets()[-2:]] == [{"since": "1"}, {}]
    assert view["catalog"]["state"] == "known" and view["catalog"]["revision"] == 2
    assert view["shelves"]["forge"] == []
    assert db.query(Installation).count() == 0


def test_a_moved_empty_delta_whose_snapshot_fails_applies_nothing_and_snapshots_next(
        db, console, linked):
    """A `since` older than the revision with both lists empty is not applied. If the
    snapshot it asks for then fails, nothing at all is applied and the next pull snapshots."""
    console.put("ins_a")
    _pull(db, console)
    console.put("ins_b")
    real = console.handle

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "since" in request.url.params:
            console.requests.append({"method": "GET", "path": request.url.path,
                                     "params": dict(request.url.params), "headers": {},
                                     "body": None})
            return httpx.Response(200, json={"revision": 2, "mode": "delta",
                                             "installations": [], "removed": []})
        return real(request)

    console.handle = handle
    console.answer = None
    _fail_the_second_get(console, httpx.ConnectError("down"))

    view = _pull(db, console)

    assert [g["params"] for g in console.gets()[-2:]] == [{"since": "1"}, {}]
    assert view["catalog"]["state"] == "unknown"
    assert view["catalog"]["revision"] is None
    assert _ids(view) == ["ins_a"]

    console.handle = real
    view = _pull(db, console)

    assert console.gets()[-1]["params"] == {}
    assert view["catalog"]["state"] == "known" and _ids(view) == ["ins_a", "ins_b"]


@pytest.mark.parametrize("removed", [
    pytest.param(..., id="absent"),
    pytest.param(None, id="null"),
    pytest.param("ins_a", id="not-a-list"),
])
def test_a_delta_without_removed_changes_nothing_and_the_next_pull_sends_no_since(
        db, console, linked, removed):
    console.put("ins_a")
    _pull(db, console)
    before = {(i.id, i.base_hash) for i in db.query(Installation)}
    body = {"revision": 2, "mode": "delta",
            "installations": [{"id": "ins_x", "connector": "github", "shelf": "forge"}]}
    if removed is not ...:
        body["removed"] = removed
    console.answer = httpx.Response(200, json=body)

    view = _pull(db, console)

    # Not applied: the row it carried is not cached and the rows already cached are untouched.
    assert view["catalog"]["state"] == "unknown"
    assert "a delta without `removed`" in view["catalog"]["reason"]
    assert _ids(view) == ["ins_a"]
    assert db.get(Installation, "ins_x") is None
    assert {(i.id, i.base_hash) for i in db.query(Installation)} == before
    assert db.get(InstallationCatalog, sync.CATALOG_ID).revision is None
    _pull(db, console)
    assert console.gets()[-1]["params"] == {}


@pytest.mark.parametrize("body,says", [
    ({"revision": 3, "mode": "delta", "installations": [], "removed": []}, "`mode` 'delta'"),
    ({"revision": 3, "mode": "snapshot", "installations": [{"connector": "github"}]},
     "needs an id"),
    ({"mode": "snapshot", "installations": []}, "no `revision`"),
    ({"revision": 3, "mode": "snapshot"}, "no `installations` list"),
])
def test_a_snapshot_the_box_cannot_read_replaces_nothing(db, console, linked, body, says):
    """Omitted is not empty. A body with no list, or with a row that names no installation,
    would otherwise empty the shelf or lose a row without saying so."""
    console.put("ins_a")
    _pull(db, console)
    state = db.get(InstallationCatalog, sync.CATALOG_ID)
    state.revision = None
    db.commit()
    console.answer = httpx.Response(200, json=body)

    view = _pull(db, console)

    assert view["catalog"]["state"] == "unknown" and says in view["catalog"]["reason"]
    assert _ids(view) == ["ins_a"]


def test_a_pull_as_another_deployment_sends_no_since(db, console, linked):
    console.put("ins_a")
    _pull(db, console)
    link = db.get(SyncLink, "instance")
    link.deployment_id = "dep_other"
    db.commit()

    _pull(db, console)

    assert console.gets()[-1]["params"] == {}


# ---- rows the catalog does not own ----------------------------------------------------------


def test_a_row_saved_on_this_box_and_never_published_survives_a_snapshot(db, console, linked):
    """Held by the org, so nothing but "the console holds no version of it" keeps the row: a
    box-held one would also survive as a key this box holds, and hide a broken filter."""
    local = svc.save_installation(db, connector="gitlab", shelf="forge", account_label="grp",
                                  holder="org")
    db.commit()
    console.put("ins_a")

    view = _pull(db, console)

    assert _ids(view) == sorted(["ins_a", local.id])
    assert {r["id"]: r["base_hash"] for r in view["shelves"]["forge"]}[local.id] is None


def test_a_removed_row_whose_key_this_box_holds_stays_as_a_local_row(db, console, linked):
    """Deleting the catalog row does not delete a key the box still holds."""
    console.put("ins_mine", holder="box", holder_deployment="dep_this", fingerprint=None)
    console.put("ins_copy", holder="org", local_copy=True)
    console.put("ins_theirs", holder="box", holder_deployment="dep_far", fingerprint=None)
    _pull(db, console)
    for ins_id in ("ins_mine", "ins_copy", "ins_theirs"):
        console.delete(ins_id)

    view = _pull(db, console)

    rows = {r["id"]: r for r in view["shelves"]["forge"]}
    assert sorted(rows) == ["ins_copy", "ins_mine"]
    assert rows["ins_mine"]["base_hash"] is None and rows["ins_mine"]["holder"] == "box"
    # The org's secret went with its row: the copy kept here is the only key, on this box.
    assert rows["ins_copy"]["holders"] == ["box"] and rows["ins_copy"]["local_copy"] is False
    assert rows["ins_copy"]["holder_deployment_id"] == "dep_this"


# ---- the token pull -------------------------------------------------------------------------


def _token(db, console, ins_id="ins_a", repo="https://github.com/Acme/App.git"):
    out = sync.installation_token(db, installation_id=ins_id, repo=repo,
                                  transport=console.transport())
    db.expire_all()
    return out


def test_a_token_pull_asks_the_org_for_one_repository(db, console, linked):
    console.put("ins_a")
    _pull(db, console)

    out = _token(db, console)

    call = console.token_calls()[0]
    assert call["path"] == f"{PATH}/ins_a/token" and call["body"] == {"repo": "github.com/acme/app"}
    assert out.status == "ok" and out.token == MINTED and out.forge == "github"
    assert out.expires_at == "2026-12-24T15:00:00Z"
    assert MINTED not in repr(out)


def test_a_connector_this_box_does_not_know_makes_no_call(db, console, linked):
    console.put("ins_j", connector="jira", shelf="tracker")
    _pull(db, console)

    out = _token(db, console, "ins_j")

    assert out.status == "refused" and out.reason == "unsupported_connector"
    assert "jira" in out.detail and console.token_calls() == []


def test_a_pulled_jira_row_is_read_only_and_unsupported_and_asks_for_no_token(db, console, linked):
    """GRPH-2849 acceptance: the console validates a publish, so a connector this box does not
    know came from a newer console. The pull keeps it, shows it read-only, and mints nothing."""
    console.put("ins_j", connector="jira", shelf="tracker")
    view = _pull(db, console)

    row = next(r for r in view["shelves"]["tracker"] if r["id"] == "ins_j")
    assert row["connector"] == "jira" and row["supported"] is False
    assert row["read_only"] is True and row["unsupported_label"] == svc.UNSUPPORTED_LABEL
    assert _token(db, console, "ins_j").reason == "unsupported_connector"
    assert console.token_calls() == []


def _stored(db, ins_id: str) -> dict:
    inst = db.get(Installation, ins_id)
    return {c.name: getattr(inst, c.name) for c in Installation.__table__.columns}


def test_an_upgrade_that_learns_the_connector_shows_the_cached_row_as_normal(
        db, console, linked, monkeypatch):
    """GRPH-2850 acceptance: unsupported is worked out when the row is shown and is never
    stored. Once the known list names the connector, the same cached row reads as a normal
    installation — no re-link, no refresh, and not one stored column changes."""
    console.put("ins_j", connector="jira", shelf="tracker")
    _pull(db, console)
    before = _stored(db, "ins_j")
    row = next(r for r in sync.catalog_view(db)["shelves"]["tracker"] if r["id"] == "ins_j")
    assert row["supported"] is False and row["read_only"] is True
    requests_before = len(console.requests)

    # The upgrade: this version now knows jira. Nothing is pulled and nothing is linked again.
    monkeypatch.setattr(svc, "KNOWN_CONNECTORS", (*svc.KNOWN_CONNECTORS, "jira"))
    db.expire_all()
    row = next(r for r in sync.catalog_view(db)["shelves"]["tracker"] if r["id"] == "ins_j")

    assert row["connector"] == "jira" and row["supported"] is True
    assert row["read_only"] is False and row["unsupported_label"] is None
    assert _stored(db, "ins_j") == before
    assert len(console.requests) == requests_before
    # The token function reads the same list, so the row is no longer refused before a call.
    out = _token(db, console, "ins_j")
    assert out.reason != "unsupported_connector" and len(console.token_calls()) == 1


@pytest.mark.parametrize("code,detail", [(409, "org_secret_missing"),
                                         (404, "unknown_installation")])
def test_a_lost_org_secret_stops_further_pulls_and_says_so(db, console, linked, code, detail):
    console.put("ins_a")
    _pull(db, console)
    console.token_answer = (code, {"detail": detail})

    first = _token(db, console)
    again = _token(db, console)

    for out in (first, again):
        assert out.status == "refused" and out.reason == detail and out.org_secret_gone
        assert "The org secret is gone" in out.detail and "new consent" in out.detail
    assert len(console.token_calls()) == 1  # the second refusal made no request
    stop = sync.catalog_view(db)["shelves"]["forge"][0]["token_stop"]
    assert stop["reason"] == detail and stop["at"]
    assert stop["detail"] == svc.ORG_SECRET_GONE
    assert all(r["method"] != "POST" or r["path"].endswith("/token")
               for r in console.requests)  # nothing started a consent


@pytest.mark.parametrize("code,body,status,reason", [
    (404, {"detail": "Not Found"}, "refused", "Not Found"),
    (403, {"detail": "holder_elsewhere", "holder": "dep_far"}, "refused", "holder_elsewhere"),
    (403, {"detail": "repo_not_granted", "repo": "github.com/acme/app"}, "refused",
     "repo_not_granted"),
    (429, {"detail": "rate_limited", "reset_at": "2026-12-24T16:00:00Z"}, "refused",
     "rate_limited"),
    (503, {"detail": "org_secret_missing"}, "unknown", "the console answered 503"),
    (200, {"expires_at": "2026-12-24T15:00:00Z"}, "unknown",
     "the console answered without a token and its expiry"),
])
def test_any_other_answer_does_not_stop_token_pulls(
        db, console, linked, code, body, status, reason):
    console.put("ins_a")
    _pull(db, console)
    console.token_answer = (code, body)

    out = _token(db, console)
    _token(db, console)

    assert (out.status, out.reason) == (status, reason) and not out.org_secret_gone
    assert out.holder == body.get("holder") and out.reset_at == body.get("reset_at")
    assert len(console.token_calls()) == 2
    assert sync.catalog_view(db)["shelves"]["forge"][0]["token_stop"] is None


def test_a_token_pull_that_gets_no_answer_is_unknown(db, console, linked):
    console.put("ins_a")
    _pull(db, console)
    console.answer = httpx.ConnectTimeout("timed out")

    out = _token(db, console)

    assert out.status == "unknown" and "ConnectTimeout" in out.reason
    assert db.get(Installation, "ins_a").token_stop is None


def test_the_stop_lifts_when_the_consoles_row_changes_and_not_before(db, console, linked):
    console.put("ins_a")
    _pull(db, console)
    console.token_answer = (409, {"detail": "org_secret_missing"})
    _token(db, console)

    _pull(db, console)  # an empty delta: the row did not change
    state = db.get(InstallationCatalog, sync.CATALOG_ID)
    state.revision = None
    db.commit()
    _pull(db, console)  # a snapshot carrying the same base_hash
    assert db.get(Installation, "ins_a").token_stop == "org_secret_missing"

    console.put("ins_a", fingerprint="SHA256:new")  # a person consented again on the console
    console.token_answer = (200, {"token": MINTED, "expires_at": "2026-12-24T15:00:00Z",
                                  "forge": "github"})
    _pull(db, console)

    assert db.get(Installation, "ins_a").token_stop is None
    assert _token(db, console).status == "ok"


def test_a_new_consent_lifts_the_stop_on_a_row_whose_publish_was_refused(db, console, linked):
    """GRPH-2854: a refused publish keeps this box's change, and the pulled row is not written
    over it — but the console's row moving is still the new consent, so the stop lifts."""
    console.put("ins_a")
    _pull(db, console)
    inst = db.get(Installation, "ins_a")
    inst.publish_conflict, inst.publish_current_hash = "stale_base_hash", inst.base_hash
    inst.account_label = "this box's change"
    db.commit()
    console.token_answer = (409, {"detail": "org_secret_missing"})
    _token(db, console)

    db.get(InstallationCatalog, sync.CATALOG_ID).revision = None
    db.commit()
    _pull(db, console)  # the same row again: no consent yet
    assert db.get(Installation, "ins_a").token_stop == "org_secret_missing"

    new = console.put("ins_a", fingerprint="SHA256:new")  # a person consented again
    console.token_answer = (200, {"token": MINTED, "expires_at": "2026-12-24T15:00:00Z",
                                  "forge": "github"})
    _pull(db, console)

    inst = db.get(Installation, "ins_a")
    assert inst.token_stop is None and inst.token_stopped_at is None
    assert inst.account_label == "this box's change"  # the refused change is still kept
    assert inst.publish_current_hash == new["base_hash"]
    assert _token(db, console).status == "ok"


def test_a_lost_org_secret_is_shown_until_a_person_consents_again(
        client, auth, db, console, linked, monkeypatch):
    """The acceptance end to end through the page: the stop is shown, the box itself starts
    nothing, and the person's new consent on the console clears it on the next pull."""
    console.install(monkeypatch)
    console.put("ins_a")
    assert client.post(f"{BASE}/pull", headers=auth).status_code == 200
    console.token_answer = (404, {"detail": "unknown_installation"})
    assert _token(db, console).org_secret_gone

    page = client.post(f"{BASE}/pull", headers=auth).json()
    stop = page["shelves"]["forge"][0]["token_stop"]
    assert stop["reason"] == "unknown_installation" and "new consent" in stop["detail"]
    assert [r["path"] for r in console.requests if r["method"] == "POST"] == [
        f"{PATH}/ins_a/token"]  # one token pull, and no consent started by the box

    console.put("ins_a", fingerprint="SHA256:new")
    console.token_answer = (200, {"token": MINTED, "expires_at": "2026-12-24T15:00:00Z",
                                  "forge": "github"})
    page = client.post(f"{BASE}/pull", headers=auth).json()

    assert page["shelves"]["forge"][0]["token_stop"] is None
    assert _token(db, console).status == "ok"


# ---- the Settings routes --------------------------------------------------------------------


def test_the_page_keeps_the_installations_after_a_failed_pull_and_says_why(
        client, auth, db, console, linked, monkeypatch):
    console.install(monkeypatch)
    console.put("ins_a")
    first = client.post(f"{BASE}/pull", headers=auth)
    assert first.status_code == 200, first.text
    assert first.json()["catalog"]["state"] == "known" and _ids(first.json()) == ["ins_a"]

    console.answer = httpx.Response(502, json={})
    failed = client.post(f"{BASE}/pull", headers=auth)

    assert failed.status_code == 200, failed.text
    assert failed.json()["catalog"]["state"] == "unknown"
    assert failed.json()["catalog"]["reason"] == "the console answered 502"
    assert _ids(failed.json()) == ["ins_a"]
    seen = len(console.requests)
    read = client.get(BASE, headers=auth)
    assert read.json() == failed.json()
    assert len(console.requests) == seen  # the read is the cache, not a call


def test_the_page_shows_an_empty_forge_shelf_only_after_a_snapshot_says_so(
        client, auth, db, console, linked, monkeypatch):
    console.install(monkeypatch)
    before = client.get(BASE, headers=auth).json()
    assert before["shelves"]["forge"] == [] and before["catalog"]["state"] == "unknown"

    after = client.post(f"{BASE}/pull", headers=auth).json()

    assert after["shelves"]["forge"] == [] and after["catalog"]["state"] == "known"
    assert after["catalog"]["revision"] == 0


@pytest.mark.parametrize("method,path", [("GET", ""), ("POST", "/pull")])
def test_hosted_refuses_both_routes(client, auth, monkeypatch, method, path):
    monkeypatch.setattr(settings, "hosted_mode", True)
    assert client.request(method, f"{BASE}{path}", headers=auth).status_code == 403


@pytest.mark.parametrize("method,path", [("GET", ""), ("POST", "/pull")])
def test_the_routes_need_a_logged_in_person(client, method, path):
    assert client.request(method, f"{BASE}{path}").status_code == 401


# ---- the on-demand token cache (GRPH-2870, P136 "Origin" part 8) ----------------------------

ORIGIN_REPO = "https://cursor.com/codebase/app"
ORIGIN_1 = "org_ORIGIN_FIRST_TOKEN_MUST_NOT_LEAK"
ORIGIN_2 = "org_ORIGIN_SECOND_TOKEN_MUST_NOT_LEAK"


def _at(minute: int):
    from datetime import datetime, timezone
    return datetime(2026, 12, 24, 14, minute, tzinfo=timezone.utc)


def _origin(console, token: str, expires: str) -> None:
    console.token_answer = (200, {"token": token, "expires_at": expires, "forge": "origin"})


def _forge(db, console, now, ins_id="ins_o", repo=ORIGIN_REPO):
    out = sync.forge_token(db, installation_id=ins_id, repo=repo, now=now,
                           transport=console.transport())
    db.expire_all()
    return out


def test_an_origin_token_that_expires_mid_drain_is_minted_again_on_the_next_call(
        db, console, linked):
    """Acceptance: a drain whose Origin token expires mid-run mints a new token on its next
    Origin call and does not abort. Origin tokens last 15 minutes; this drain runs 40."""
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "2026-12-24T14:15:00Z")

    first = _forge(db, console, _at(0))
    assert first.status == "ok" and first.token == ORIGIN_1 and not first.cached
    held = first.token  # the call in progress keeps the token it started with

    # Inside the token's life every Origin call reuses it: no request, no timer.
    again = _forge(db, console, _at(14))
    assert again.status == "ok" and again.token == ORIGIN_1 and again.cached
    assert len(console.token_calls()) == 1

    # Past `expires_at`: the next Origin call mints, and the drain carries on.
    _origin(console, ORIGIN_2, "2026-12-24T14:31:00Z")
    after = _forge(db, console, _at(16))
    assert after.status == "ok" and after.token == ORIGIN_2 and not after.cached
    assert after.forge == "origin" and len(console.token_calls()) == 2
    assert held == ORIGIN_1  # the mint replaced the cache, not the caller's token

    later = _forge(db, console, _at(30))
    assert later.token == ORIGIN_2 and later.cached and len(console.token_calls()) == 2
    assert ORIGIN_2 not in repr(later)


def test_the_cache_holds_the_token_encrypted_per_repository(db, console, linked):
    from app.models import InstallationToken
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "2026-12-24T14:15:00Z")

    _forge(db, console, _at(0))
    _forge(db, console, _at(1), repo="https://cursor.com/codebase/other")

    rows = db.query(InstallationToken).order_by(InstallationToken.repo).all()
    assert [r.repo for r in rows] == ["cursor.com/codebase/app", "cursor.com/codebase/other"]
    assert len(console.token_calls()) == 2
    if secrets.encryption_enabled():
        assert all(ORIGIN_1 not in r.token for r in rows)


def test_a_failed_mint_after_expiry_hands_out_no_expired_token(db, console, linked):
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "2026-12-24T14:15:00Z")
    _forge(db, console, _at(0))

    console.answer = httpx.ConnectError("down")
    out = _forge(db, console, _at(20))

    assert out.status == "unknown" and out.token is None


def test_a_stopped_installation_hands_out_no_cached_token(db, console, linked):
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "2026-12-24T14:15:00Z")
    _forge(db, console, _at(0))
    db.get(Installation, "ins_o").token_stop = "org_secret_missing"
    db.commit()

    out = _forge(db, console, _at(1))

    assert out.status == "refused" and out.org_secret_gone and out.token is None
    assert len(console.token_calls()) == 1


def test_a_token_with_an_unreadable_expiry_is_used_once_and_not_cached(db, console, linked):
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "soon")

    assert _forge(db, console, _at(0)).token == ORIGIN_1
    assert _forge(db, console, _at(1)).cached is False
    assert len(console.token_calls()) == 2


def test_github_follows_the_same_on_demand_rule(db, console, linked):
    console.put("ins_a")
    _pull(db, console)

    first = _forge(db, console, _at(0), ins_id="ins_a", repo="https://github.com/Acme/App.git")
    second = _forge(db, console, _at(59), ins_id="ins_a", repo="github.com/acme/app")

    assert first.token == second.token == MINTED and second.cached
    assert len(console.token_calls()) == 1


def test_two_calls_that_mint_with_an_empty_cache_both_get_a_token_and_the_last_is_cached(
        db, console, linked, monkeypatch):
    """Another call cached its own mint between this call's read and its write. Neither
    waited and neither fails: this call keeps its token, and the cache keeps the last one."""
    from app.models import InstallationToken
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "2026-12-24T14:15:00Z")
    real, reads = sync._cached, []

    def stale(db, installation_id, repo_name):
        reads.append(repo_name)
        if len(reads) == 2:  # the other call's row lands after this call looked
            db.add(InstallationToken(installation_id=installation_id, repo=repo_name,
                                     token=secrets.encrypt(ORIGIN_2), forge="origin",
                                     expires_at=_at(14), minted_at=_at(0)))
            db.flush()
            return None
        return real(db, installation_id, repo_name)

    monkeypatch.setattr(sync, "_cached", stale)
    out = _forge(db, console, _at(0))
    monkeypatch.setattr(sync, "_cached", real)

    assert out.status == "ok" and out.token == ORIGIN_1 and len(reads) == 3
    [row] = db.query(InstallationToken).all()
    assert secrets.decrypt(row.token) == ORIGIN_1
    again = _forge(db, console, _at(5))
    assert again.cached and again.token == ORIGIN_1 and len(console.token_calls()) == 1


def test_two_overlapping_token_requests_with_an_empty_cache_both_mint_and_neither_waits(
        db, console, linked):
    """GRPH-2878, P136 "Drains and CI" part 4: two drains that need a token at the same
    moment each mint their own. The second request runs to completion — on its own session
    and thread — while the first is still inside its mint; a lock around the mint would make
    it wait and the join below would time out. Both tokens are valid; the cache keeps the
    one that arrived last, which is the first request's, written after the second's."""
    import threading

    from app.models import InstallationToken
    console.put("ins_o", connector="origin")
    _pull(db, console)
    tokens = iter([ORIGIN_1, ORIGIN_2])
    other: dict = {}

    def the_other_drain() -> None:
        session = SessionLocal()
        try:
            other["out"] = sync.forge_token(session, installation_id="ins_o", repo=ORIGIN_REPO,
                                            now=_at(0), transport=httpx.MockTransport(handle))
        except Exception as exc:  # noqa: BLE001 — asserted below, not swallowed
            other["error"] = exc
        finally:
            session.close()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            mine = next(tokens)
            if mine == ORIGIN_1:  # the first request is mid-mint: the second starts now
                worker = threading.Thread(target=the_other_drain)
                worker.start()
                worker.join(timeout=20)
                assert not worker.is_alive(), "the second request waited on the first"
            _origin(console, mine, "2026-12-24T14:15:00Z")
        return console.handle(request)

    first = sync.forge_token(db, installation_id="ins_o", repo=ORIGIN_REPO, now=_at(0),
                             transport=httpx.MockTransport(handle))
    db.expire_all()

    assert "error" not in other, other.get("error")
    second = other["out"]
    assert first.status == "ok" and first.token == ORIGIN_1 and not first.cached
    assert second.status == "ok" and second.token == ORIGIN_2 and not second.cached
    assert len(console.token_calls()) == 2, "each drain minted its own token"
    [row] = db.query(InstallationToken).all()
    assert secrets.decrypt(row.token) == ORIGIN_1, "the cache keeps whichever arrived last"


def test_a_cached_token_the_box_can_no_longer_read_is_minted_again(db, console, linked):
    from app.models import InstallationToken
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "2026-12-24T14:15:00Z")
    _forge(db, console, _at(0))
    db.query(InstallationToken).one().token = ""
    db.commit()

    out = _forge(db, console, _at(1))

    assert out.token == ORIGIN_1 and not out.cached and len(console.token_calls()) == 2


def test_forgetting_a_token_makes_the_next_call_mint(db, console, linked):
    console.put("ins_o", connector="origin")
    _pull(db, console)
    _origin(console, ORIGIN_1, "2026-12-24T14:15:00Z")
    _forge(db, console, _at(0))

    assert sync.forget_token(db, installation_id="ins_o", repo=ORIGIN_REPO) is True
    assert sync.forget_token(db, installation_id="ins_o", repo=ORIGIN_REPO) is False
    _origin(console, ORIGIN_2, "2026-12-24T14:20:00Z")
    out = _forge(db, console, _at(5))

    assert out.token == ORIGIN_2 and not out.cached and len(console.token_calls()) == 2
