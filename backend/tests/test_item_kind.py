"""GRPH-1358: an item records what kind of change it is — feature, fix or chore — or nothing.

Empty is the third answer, "not recorded", and must never be read as "not a feature": rows
that predate the column stay empty rather than being guessed at.
"""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from tests.prd_approve import approve_id
from tests.decompose_call import decompose

BODY = "# Spec\n\n## Ingest\nread the feed\n\n## Transform\nnormalize\n"


def _key(client, auth):
    return client.post("/api/api-keys", json={"name": "kind-agent", "project_id": "core"},
                       headers=auth).json()["plaintext"]


def _mcp(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": args}}, headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_mcp_create_with_kind_reads_back(client, auth):
    key = _key(client, auth)
    made = _mcp(client, key, "create_item", {"title": "New thing", "kind": "feature"})
    assert not made.get("isError"), made
    item_id = made["structuredContent"]["id"]
    assert made["structuredContent"]["kind"] == "feature"
    # Every read surface: MCP details, REST detail, REST list.
    got = _mcp(client, key, "get_item_details", {"id": item_id})["structuredContent"]
    assert got["kind"] == "feature"
    assert client.get(f"/api/items/{item_id}", headers=auth).json()["kind"] == "feature"
    rows = client.get("/api/items?project_id=core", headers=auth).json()
    assert next(r for r in rows if r["id"] == item_id)["kind"] == "feature"


def test_mcp_update_sets_kind(client, auth):
    key = _key(client, auth)
    item_id = _mcp(client, key, "create_item", {"title": "Tidy"})["structuredContent"]["id"]
    out = _mcp(client, key, "update_item", {"id": item_id, "kind": "chore"})
    assert out["structuredContent"]["kind"] == "chore"


def test_bad_kind_is_refused_naming_allowed_values(client, auth):
    key = _key(client, auth)
    r = _mcp(client, key, "create_item", {"title": "Typo", "kind": "feat"})
    assert r["isError"] is True
    err = r["structuredContent"]["error"]
    text = f"{err.get('message', '')} {err.get('hint', '')}"
    for allowed in ("feature", "fix", "performance", "chore"):
        assert allowed in text, text
    item_id = _mcp(client, key, "create_item", {"title": "Ok"})["structuredContent"]["id"]
    r = _mcp(client, key, "update_item", {"id": item_id, "kind": "feat"})
    assert r["isError"] is True


def test_rest_refuses_bad_kind_and_accepts_good(client, auth):
    bad = client.post("/api/items", json={"title": "x", "project_id": "core", "kind": "feat"},
                      headers=auth)
    assert bad.status_code == 422
    assert "feature, fix, performance, chore" in bad.json()["detail"]
    ok = client.post("/api/items", json={"title": "x", "project_id": "core", "kind": "feature"},
                     headers=auth)
    assert ok.status_code == 201 and ok.json()["kind"] == "feature"
    r = client.patch(f"/api/items/{ok.json()['id']}", json={"kind": "nope"}, headers=auth)
    assert r.status_code == 422
    r = client.patch(f"/api/items/{ok.json()['id']}", json={"kind": "chore"}, headers=auth)
    assert r.json()["kind"] == "chore"


# ---- GRPH-3485: `performance`, and a type before `next`. This file runs with the check on
# ---- (tests/conftest.py KIND_GATE_FILES), as production does. --------------------------------


def test_performance_is_set_on_rest_and_mcp_and_filters_the_flow_page(client, auth):
    made = client.post("/api/items", headers=auth,
                       json={"title": "Faster list", "project_id": "core", "kind": "performance"})
    assert made.status_code == 201 and made.json()["kind"] == "performance"
    other = client.post("/api/items", headers=auth,
                        json={"title": "Becomes perf", "project_id": "core", "kind": "feature"})
    r = client.patch(f"/api/items/{other.json()['id']}", json={"kind": "performance"},
                     headers=auth)
    assert r.status_code == 200 and r.json()["kind"] == "performance"
    key = _key(client, auth)
    out = _mcp(client, key, "create_item", {"title": "Faster claim", "kind": "performance"})
    assert out["structuredContent"]["kind"] == "performance"
    item_id = _mcp(client, key, "create_item", {"title": "Later perf"})["structuredContent"]["id"]
    out = _mcp(client, key, "update_item", {"id": item_id, "kind": "performance"})
    assert out["structuredContent"]["kind"] == "performance"
    flow = client.get("/api/flow", headers=auth, params={
        "project_id": "core", "start": "2026-11-10T00:00:00+00:00",
        "end": "2026-11-17T00:00:00+00:00", "kind": "performance"})
    assert flow.status_code == 200, flow.text
    assert flow.json()["filters"]["kind"] == "performance"
    assert flow.json()["available_filters"]["kinds"] == ["feature", "fix", "performance", "chore"]


def test_rest_refuses_an_untyped_task_in_next_naming_the_four_choices(client, auth):
    direct = client.post("/api/items", headers=auth,
                         json={"title": "Straight to next", "project_id": "core", "status": "next"})
    assert direct.status_code == 422
    assert "needs a type" in direct.json()["detail"]
    assert "feature, fix, performance, chore" in direct.json()["detail"]
    held = client.post("/api/items", headers=auth,
                       json={"title": "Backlog first", "project_id": "core"}).json()["id"]
    moved = client.patch(f"/api/items/{held}", json={"status": "next"}, headers=auth)
    assert moved.status_code == 422
    assert "feature, fix, performance, chore" in moved.json()["detail"]
    got = client.get(f"/api/items/{held}", headers=auth).json()
    assert (got["status"], got["kind"]) == ("backlog", "")  # not moved, and nothing filled in
    typed = client.patch(f"/api/items/{held}", json={"status": "next", "kind": "performance"},
                         headers=auth)
    assert typed.status_code == 200
    assert (typed.json()["status"], typed.json()["kind"]) == ("next", "performance")


def test_mcp_refuses_an_untyped_task_in_next_naming_the_four_choices(client, auth):
    key = _key(client, auth)

    def refusal(result):
        assert result["isError"] is True, result
        err = result["structuredContent"]["error"]
        return f"{err.get('message', '')} {err.get('hint', '')}"

    text = refusal(_mcp(client, key, "create_item", {"title": "Agent next", "status": "next"}))
    assert "needs a type" in text and "feature, fix, performance, chore" in text
    item_id = _mcp(client, key, "create_item", {"title": "Agent backlog"})["structuredContent"]["id"]
    text = refusal(_mcp(client, key, "update_item", {"id": item_id, "status": "next"}))
    assert "needs a type" in text and "feature, fix, performance, chore" in text
    out = _mcp(client, key, "update_item", {"id": item_id, "status": "next", "kind": "feature"})
    assert not out.get("isError"), out
    assert (out["structuredContent"]["status"], out["structuredContent"]["kind"]) == (
        "next", "feature")


def test_rest_and_mcp_refuse_a_new_blocked_task_with_no_type_on_its_way_to_next(client, auth):
    """`blocked` is not a way round the check: a task filed after it shipped is held to it
    from `blocked` as it is from `backlog`."""
    held = client.post("/api/items", headers=auth,
                       json={"title": "Blocked first", "project_id": "core"}).json()["id"]
    blocked = client.patch(f"/api/items/{held}", headers=auth,
                           json={"status": "blocked",
                                 "blocker": "a person installs the release, then this continues"})
    assert blocked.status_code == 200, blocked.text
    moved = client.patch(f"/api/items/{held}", json={"status": "next", "blocker": ""},
                         headers=auth)
    assert moved.status_code == 422
    assert "needs a type" in moved.json()["detail"]
    assert "feature, fix, performance, chore" in moved.json()["detail"]
    got = client.get(f"/api/items/{held}", headers=auth).json()
    assert (got["status"], got["kind"]) == ("blocked", "")
    assert "kind_exempt" not in got  # the mark is the server's, not a field a caller sets

    key = _key(client, auth)
    out = _mcp(client, key, "update_item", {"id": held, "status": "next", "blocker": ""})
    assert out["isError"] is True, out
    err = out["structuredContent"]["error"]
    assert "feature, fix, performance, chore" in f"{err.get('message', '')} {err.get('hint', '')}"
    out = _mcp(client, key, "update_item",
               {"id": held, "status": "next", "blocker": "", "kind": "performance"})
    assert not out.get("isError"), out
    assert (out["structuredContent"]["status"], out["structuredContent"]["kind"]) == (
        "next", "performance")


def test_a_caller_cannot_set_the_mark_that_exempts_an_older_task(client, auth):
    """`kind_exempt` is written by the `kind_exempt` migration only. Sent on a create or an edit it is not
    stored, so it is not a way to put a new task in `next` with no type."""
    from app.db import SessionLocal
    from app.models import Item

    made = client.post("/api/items", headers=auth, json={
        "title": "Claims the mark", "project_id": "core", "kind_exempt": True})
    assert made.status_code == 201, made.text
    item_id = made.json()["id"]
    client.patch(f"/api/items/{item_id}", headers=auth, json={"kind_exempt": True})
    key = _key(client, auth)
    _mcp(client, key, "update_item", {"id": item_id, "kind_exempt": True})
    with SessionLocal() as db:
        row = db.query(Item).filter(Item.title == "Claims the mark").one()
        assert row.kind_exempt is False
    moved = client.patch(f"/api/items/{item_id}", json={"status": "next"}, headers=auth)
    assert moved.status_code == 422


def test_the_drain_pass_that_clears_a_stale_blocker_leaves_a_task_with_no_type_in_backlog(
        client, auth):
    """gbfleet's `clear_stale_blockers`, through the real client against this server. It asks
    for `next`, the server refuses a new task with no type, and the pass sends `backlog`: the
    blocker is gone, the pass did not stop, and nothing named a type. A task that was past
    backlog when this shipped goes to `next` on the same pass."""
    import sys

    import httpx

    src = Path(__file__).resolve().parents[2] / "fleet" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from gbfleet import supervisor
    from gbfleet.client import Graphban

    from app.db import SessionLocal
    from app.models import Item
    from app.services import items as items_svc

    assert supervisor.NEEDS_A_TYPE in items_svc.missing_kind_message()
    with SessionLocal() as db:
        dep = items_svc.create_item(db, title="Landed dep", project_id="core", kind="feature")
        new = items_svc.create_item(db, title="New and stale", project_id="core")
        older = items_svc.create_item(db, title="Older and stale", project_id="core")
        dep.status = "done"
        for row in (new, older):
            row.status, row.blocker = "blocked", f"needs {dep.key}"
        older.kind_exempt = True  # as the `kind_exempt` migration leaves it
        db.commit()
        new_id, older_id, new_key, older_key = new.id, older.id, new.key, older.key

    class _Bridge(httpx.BaseTransport):
        def handle_request(self, request):
            headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in {"host", "content-length"}}
            sent = client.request(request.method, request.url.path, content=request.content,
                                  headers=headers)
            return httpx.Response(sent.status_code, content=sent.content, headers={
                "content-type": sent.headers.get("content-type", "application/json")})

    gb = Graphban(base_url="http://testserver", api_key=_key(client, auth), transport=_Bridge(),
                  allowed=frozenset({"search_items", "update_item", "get_item_details"}))
    cleared = supervisor.clear_stale_blockers(gb)
    assert {new_key, older_key} <= set(cleared)
    with SessionLocal() as db:
        new, older = db.get(Item, new_id), db.get(Item, older_id)
        assert (new.status, new.blocker, new.kind) == ("backlog", "", "")
        assert (older.status, older.blocker, older.kind) == ("next", "", "")


def test_the_kind_exempt_migration_marks_the_tasks_past_backlog_and_no_others():
    """Run the migration's own upgrade() against rows in every status. The mark goes on what
    was past backlog; no type is filled in; a row inserted afterwards has no mark.

    The file is found by name, not number: trunk has taken this migration's number three
    times, and each renumber is a rename plus the two revision lines."""
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    [path] = versions.glob("*_item_kind_exempt.py")
    spec = importlib.util.spec_from_file_location("mig_item_kind_exempt", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert mig.revision == path.name[:4]
    assert int(mig.down_revision) == int(mig.revision) - 1

    engine = sa.create_engine("sqlite://")
    statuses = ["backlog", "next", "in_progress", "review", "done", "blocked"]
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE items (id VARCHAR PRIMARY KEY, status VARCHAR, "
            "kind VARCHAR NOT NULL DEFAULT '')"))
        for status in statuses:
            conn.execute(sa.text("INSERT INTO items (id, status) VALUES (:i, :s)"),
                         {"i": f"OLD-{status}", "s": status})
        conn.execute(sa.text(
            "INSERT INTO items (id, status, kind) VALUES ('OLD-typed', 'backlog', 'fix')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
        conn.execute(sa.text("INSERT INTO items (id, status) VALUES ('NEW-blocked', 'blocked')"))
        rows = {r.id: (bool(r.kind_exempt), r.kind) for r in conn.execute(sa.text(
            "SELECT id, kind_exempt, kind FROM items"))}
    assert rows == {
        "OLD-backlog": (False, ""), "OLD-next": (True, ""), "OLD-in_progress": (True, ""),
        "OLD-review": (True, ""), "OLD-done": (True, ""), "OLD-blocked": (True, ""),
        "OLD-typed": (False, "fix"), "NEW-blocked": (False, ""),
    }


def test_bug_tag_without_kind_defaults_to_fix(client, auth):
    key = _key(client, auth)
    # The default makes it a fix, so an agent must scope and shape it (GRPH-1683).
    line = _mcp(client, key, "create_line", {})["structuredContent"]["id"]
    out = _mcp(client, key, "create_item",
               {"title": "It broke", "tags": ["Bug"], "line_id": line,
                "description": "x\n\n## Acceptance\n- fixed\n", "touchpoints": ["a.py"]})
    assert out["structuredContent"]["kind"] == "fix"
    # An explicit kind wins over the tag default.
    out = _mcp(client, key, "create_item",
               {"title": "Bug-tagged chore", "tags": ["bug"], "kind": "chore"})
    assert out["structuredContent"]["kind"] == "chore"


def test_untagged_item_without_kind_is_not_recorded_not_feature(client, auth):
    key = _key(client, auth)
    out = _mcp(client, key, "create_item", {"title": "Plain"})
    assert out["structuredContent"]["kind"] == ""


def test_decompose_create_files_features(client, auth):
    prd = client.post("/api/prds", json={"title": "Spec", "body": BODY, "project_id": "core"},
                      headers=auth).json()
    approve_id(prd["id"])
    created = decompose(client, auth, prd["id"], create=True)["created"]
    assert len(created) == 2
    for item_id in created:
        assert client.get(f"/api/items/{item_id}", headers=auth).json()["kind"] == "feature"


def test_migration_leaves_existing_rows_empty_not_feature():
    """Run 0187's own upgrade() against a table that already holds a row."""
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0187_item_kind.py"
    spec = importlib.util.spec_from_file_location("mig_0187", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert mig.down_revision == "0186"

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE items (id VARCHAR PRIMARY KEY, title VARCHAR)"))
        conn.execute(sa.text("INSERT INTO items (id, title) VALUES ('OLD-1', 'shipped long ago')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
        kind = conn.execute(sa.text("SELECT kind FROM items WHERE id = 'OLD-1'")).scalar_one()
    assert kind == ""

