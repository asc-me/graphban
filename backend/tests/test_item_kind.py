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

