"""CI files one shard-weight refresh item, and the gate key can file only that.

GRPH-2771. The count that used to fail a pull request is main's. When it passes
25, the `ci` job finds or files one maintenance item and does not file a second
while that item is open. The credential is the swamp gate key CI already holds
(`origin=gban_swamp_setup`, or the name `{project} swamp gate`). A fleet worker's
gate key is a different credential and can still create ordinary items.
"""
from __future__ import annotations

import importlib.util

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Item
from app.services import items as items_svc
from app.services import keys as keys_svc
from app.services import lines as lines_svc

TITLE = items_svc.SHARD_WEIGHT_TITLE
SENTINEL = {"title": TITLE, "tags": ["bug", "maintenance", "shard-weight"],
            "status": "next", "kind": "fix"}


def _rpc(client, key, name, arguments):
    return client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }, headers={"X-API-Key": key}).json()


def _error(out):
    result = out.get("result") or {}
    if not result.get("isError"):
        return None
    return (result.get("structuredContent") or {}).get("error") or {}


def _ok(out):
    assert not (out.get("result") or {}).get("isError"), out
    return out["result"]["structuredContent"]


def _project(client, auth, name):
    return client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]


def _mint(client, auth, proj, *, scopes, name="t", origin=None):
    body = {"name": name, "scopes": scopes, "project_id": proj}
    if origin is not None:
        body["origin"] = origin
    return client.post("/api/api-keys", json=body, headers=auth).json()["plaintext"]


def _gate(client, auth, proj, *, origin="gban_swamp_setup", name=None):
    return _mint(client, auth, proj, scopes=["read", "write", "gate"],
                 name=name or f"{proj} swamp gate", origin=origin)


def _script():
    path = importlib.util.spec_from_file_location(
        "shard_weight_refresh",
        __import__("pathlib").Path(__file__).resolve().parents[2]
        / "scripts" / "shard_weight_refresh.py",
    )
    mod = importlib.util.module_from_spec(path)
    path.loader.exec_module(mod)
    return mod


def _line(proj):
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        return line.key


def test_ci_files_one_refresh_item_and_a_second_run_does_not(client, auth):
    """Main past the limit files one item. The next call returns it, created false."""
    proj = _project(client, auth, "ShardRefresh")
    line_key = _line(proj)
    key = _gate(client, auth, proj)
    first = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    assert first["created"] is True
    assert first["title"] == TITLE
    assert first["status"] == "next"
    assert first["kind"] == "fix"
    assert first["line_id"] == line_key
    assert {"bug", "maintenance", "shard-weight"} <= set(first["tags"])
    # The caller sent no body and no touchpoints. The stored row has both, so the
    # drain can claim it. No deadline column exists; `date` stays empty.
    assert "shard_weights.json" in " ".join(first["touchpoints"])
    with SessionLocal() as db:
        row = db.get(Item, keys_svc.resolve_item(db, first["id"]))
        assert row.date == ""
        assert "## Acceptance" in (row.description or "")
    second = _ok(_rpc(client, key, "create_item", {
        "title": TITLE, "tags": ["shard-weight"], "description": "ignore me",
        "touchpoints": ["not/the/canonical.py"], "status": "backlog",
    }))
    assert second["created"] is False
    assert second["id"] == first["id"]
    assert second["status"] == "next"
    assert "not/the/canonical.py" not in second["touchpoints"]
    with SessionLocal() as db:
        rows = db.scalars(select(Item).where(
            Item.project_id == proj, Item.title == TITLE)).all()
        assert len(rows) == 1


def test_a_done_refresh_does_not_block_the_next_filing(client, auth):
    proj = _project(client, auth, "ShardRefreshDone")
    _line(proj)
    key = _gate(client, auth, proj)
    first = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    with SessionLocal() as db:
        row = db.get(Item, keys_svc.resolve_item(db, first["id"]))
        row.status = "done"
        db.commit()
    second = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    assert second["created"] is True
    assert second["id"] != first["id"]


def test_an_overlapping_line_item_does_not_block_the_filing(client, auth):
    """`agent_create` is false so check_duplicates cannot refuse the CI filing.

    Sabotage: pass `agent_create=True` in `ensure_shard_weight_refresh` and this
    call comes back a validation error naming the open item.
    """
    from app.services.clustering import shared_touchpoints
    assert shared_touchpoints(
        ["backend/tests/sharding.py"], list(items_svc.SHARD_WEIGHT_TOUCHPOINTS))
    proj = _project(client, auth, "ShardRefreshOverlap")
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        items_svc.create_item(
            db, title="other weight work", project_id=proj, kind="fix",
            line_id=line.id, status="next",
            description="## Acceptance\n- measured\n",
            touchpoints=["backend/tests/sharding.py"],
            agent_create=False,
        )
    key = _gate(client, auth, proj)
    filed = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    assert filed["created"] is True
    assert filed["title"] == TITLE


def test_the_ci_gate_key_cannot_file_anything_else(client, auth):
    proj = _project(client, auth, "ShardRefreshBox")
    _line(proj)
    key = _gate(client, auth, proj)
    err = _error(_rpc(client, key, "create_item", {"title": "a planner item"}))
    assert err and err.get("code") == "unauthorized", err
    assert err.get("rule_id") == "gate.shard_weight_refresh"
    assert "shard-weight" in (err.get("message") or "")
    # Registering does not widen the key: a pull request can call register_agent.
    agent = _ok(_rpc(client, key, "register_agent",
                     {"label": "ci-bypass", "role_hint": "worker"}))
    again = _error(_rpc(client, key, "create_item",
                        {"title": "a planner item", "agent_id": agent["agent_id"]}))
    assert again and again.get("code") == "unauthorized", again
    assert again.get("rule_id") == "gate.shard_weight_refresh"


def test_the_swamp_name_is_boxed_even_without_the_origin(client, auth):
    """Migration 0177 classifies `{project} swamp gate` as the CI key."""
    proj = _project(client, auth, "ShardRefreshName")
    _line(proj)
    key = _mint(client, auth, proj, scopes=["read", "write", "gate"],
                name=f"{proj} swamp gate")
    err = _error(_rpc(client, key, "create_item", {"title": "ordinary"}))
    assert err and err.get("code") == "unauthorized", err
    assert err.get("rule_id") == "gate.shard_weight_refresh"


def test_a_worker_gate_key_can_still_create_an_ordinary_item(client, auth):
    """Fleet workers carry `gate` too. Boxing every gate key would refuse them."""
    proj = _project(client, auth, "ShardRefreshWorker")
    _line(proj)
    key = _mint(client, auth, proj, scopes=["read", "write", "gate"],
                name="fleet worker", origin="fleet")
    made = _ok(_rpc(client, key, "create_item",
                    {"title": "ordinary worker item", "kind": "chore"}))
    assert made["title"] == "ordinary worker item"
    assert made["title"] != TITLE


def test_a_write_key_cannot_file_the_refresh_item(client, auth):
    proj = _project(client, auth, "ShardRefreshWrite")
    _line(proj)
    key = _mint(client, auth, proj, scopes=["read", "write"])
    err = _error(_rpc(client, key, "create_item", dict(SENTINEL)))
    assert err and err.get("code") == "unauthorized", err
    assert err.get("rule_id") == "gate.shard_weight_refresh"
    assert "gate" in (err.get("message") or "").lower()
    ordinary = _ok(_rpc(client, key, "create_item", {"title": "still ordinary"}))
    assert ordinary["title"] == "still ordinary"


def test_a_project_with_no_line_is_a_validation_not_a_silent_skip(client, auth):
    proj = _project(client, auth, "ShardRefreshNoLine")
    key = _gate(client, auth, proj)
    err = _error(_rpc(client, key, "create_item", dict(SENTINEL)))
    assert err and err.get("code") == "validation", err
    assert "create_line" in (err.get("message") or "")


def test_the_script_names_the_new_file_and_the_unset_secret(tmp_path, monkeypatch, capsys):
    mod = _script()
    assert mod.TITLE == TITLE
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    verdict = {
        "failed": False,
        "new_unweighted": ["tests/test_added_by_pr.py"],
        "main_unweighted_count": 25,
        "main_over_limit": False,
        "head_unweighted_count": 26,
    }
    from tests import sharding
    text = sharding.weight_summary(verdict)
    mod.publish(text, verdict["new_unweighted"])
    written = summary.read_text()
    assert "tests/test_added_by_pr.py" in written
    assert "not failed" in written
    assert "tests/test_added_by_pr.py" in capsys.readouterr().out
    over = {**verdict, "main_unweighted_count": 26, "main_over_limit": True}
    key, note = mod.outcome(over, ledger=False, found=None, filed=None, error=None)
    assert key is None and "GRAPHBAN_GATE_KEY" in note
    assert "was not filed" in sharding.weight_summary(over, file_note=note)
    # A second run that finds the open item does not describe a new filing.
    again, again_note = mod.outcome(
        over, ledger=True, found=None, filed={"id": "GRPH-9", "created": False}, error=None)
    assert again == "GRPH-9" and again_note is None


def test_an_unreadable_base_does_not_judge_or_file(capsys):
    mod = _script()
    rc = mod.main(["--base", "0000000000000000000000000000000000000000", "--head", "HEAD"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "could not read the base tree" in out
    assert "nothing to report" not in out
