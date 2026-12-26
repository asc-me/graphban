"""CI files one shard-weight refresh item, and the gate key can file only that.

GRPH-2771. The count that used to fail a pull request is main's. When it passes
25, the `ci` job finds or files one maintenance item and does not file a second
while that item is open. The credential is the swamp gate key CI already holds
(`origin=gban_swamp_setup`, or the name `{project} swamp gate`). A fleet worker's
gate key is a different credential and can still create ordinary items.
"""
from __future__ import annotations

import importlib.util
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Item, utcnow
from app.services import flow_stages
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


# GRPH-3086: `done` is written at sign-off, before the merge reaches main.

PR_URL = "https://github.com/acme/app/pull/3966"
PR_OPENED = {"kind": "url", "url": PR_URL, "detail": "draft PR opened by gbfleet for gb/line-1"}
MERGED = {"kind": "url", "url": PR_URL, "commit": "5fcb8f044fe0f4893a13f849228177c43045219b",
          "detail": f"merged by gbfleet: squash of {PR_URL} landed as 5fcb8f044fe0"}


def _finish(item_id, *evidence, **fields):
    """Mark the item `done` with these evidence rows, as sign-off and the Merger write them."""
    with SessionLocal() as db:
        row = db.get(Item, keys_svc.resolve_item(db, item_id))
        row.status = "done"
        row.evidence = [*(row.evidence or []), *evidence]
        db.flush()
        for name, value in fields.items():
            setattr(row, name, value)
        db.commit()


def test_a_done_refresh_waiting_to_merge_blocks_a_second_filing_until_it_lands(client, auth):
    """Main is over the limit until the merge, not until the sign-off.

    Sabotage: drop `landing_shard_weight_item` from `ensure_shard_weight_refresh` and
    the second call files a duplicate.
    """
    proj = _project(client, auth, "ShardRefreshLanding")
    _line(proj)
    key = _gate(client, auth, proj)
    first = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    _finish(first["id"], PR_OPENED)
    waiting = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    assert waiting["created"] is False
    assert waiting["id"] == first["id"]
    assert waiting["status"] == "done"
    with SessionLocal() as db:
        assert len(db.scalars(select(Item).where(
            Item.project_id == proj, Item.title == TITLE)).all()) == 1
    # It landed, and main passed the limit again: that is new work.
    _finish(first["id"], MERGED)
    again = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    assert again["created"] is True
    assert again["id"] != first["id"]


@pytest.mark.parametrize("case", ["merged_on_github", "closed_on_github", "duplicate", "expired"])
def test_a_done_refresh_nobody_is_merging_does_not_block(client, auth, case):
    """An item whose merge will never be recorded must not stop refreshes for good."""
    proj = _project(client, auth, f"ShardRefreshOver{case}")
    _line(proj)
    key = _gate(client, auth, proj)
    first = _ok(_rpc(client, key, "create_item", dict(SENTINEL)))
    now = utcnow()
    evidence, fields = [PR_OPENED], {}
    if case.endswith("_on_github"):
        evidence.append({"kind": "note", "url": PR_URL, "detail": flow_stages.forge_note(
            "3966", case.split("_")[0], now)})
    elif case == "duplicate":
        fields["resolution"] = {"kind": "duplicate", "of": "X-1", "reason": "same work"}
    else:
        fields["done_at"] = now - items_svc.SHARD_WEIGHT_LANDING_WAIT - timedelta(minutes=1)
    _finish(first["id"], *evidence, **fields)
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


# GRPH-2908: main's count comes from main's current tip, not the PR event's base.

def _g(cwd, *args):
    import subprocess
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def _commit_tree(repo, files, weights, msg):
    """Replace `backend/tests` with `files` (names) and the table `weights`."""
    import json
    import shutil
    tests = repo / "backend" / "tests"
    if tests.exists():
        shutil.rmtree(tests)
    tests.mkdir(parents=True)
    for name in files:
        (tests / name).write_text("def test_x():\n    pass\n")
    (tests / "shard_weights.json").write_text(json.dumps(weights))
    _g(repo, "add", "-A")
    _g(repo, "commit", "-q", "-m", msg)
    return _g(repo, "rev-parse", "HEAD")


def _repos(tmp_path):
    """An origin whose main moved past a PR's base, and a clone holding the PR.

    `stale` has 30 unweighted files (over the limit of 25). `tip` weighs all 30.
    The PR head is cut from `stale` and adds one unweighted file. The clone's
    `origin/main` is left at `stale`, as a checkout made before the refresh.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _g(origin, "init", "-q", "-b", "main")
    _g(origin, "config", "user.email", "t@example.invalid")
    _g(origin, "config", "user.name", "t")
    old = [f"test_old_{i}.py" for i in range(30)]
    measured = {f"tests/test_w_{i}.py": float(i + 1) for i in range(10)}
    base_files = [*old, *(p.split("/")[1] for p in measured)]
    stale = _commit_tree(origin, base_files, measured, "stale")
    clone = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(origin), str(clone))
    _g(clone, "config", "user.email", "t@example.invalid")
    _g(clone, "config", "user.name", "t")
    _g(clone, "checkout", "-q", "-b", "pr", stale)
    head = _commit_tree(clone, [*base_files, "test_added_by_pr.py"], measured, "pr")
    refreshed = {**measured, **{f"tests/{n}": float(100 + i) for i, n in enumerate(old)}}
    tip = _commit_tree(origin, base_files, refreshed, "refresh")
    return origin, clone, stale, head, tip


def _run(mod, monkeypatch, cwd, argv, *, ledger=True):
    calls = []

    def fake(url, key, name, arguments, **_kw):
        calls.append(name)
        if name == "create_item":
            return {"id": "GRPH-77", "created": True}
        return {"results": [], "has_more": False}

    monkeypatch.chdir(cwd)
    monkeypatch.setattr(mod, "call_tool", fake)
    if ledger:
        monkeypatch.setenv("GRAPHBAN_URL", "http://ledger.invalid")
        monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert mod.main(argv) == 0
    return calls


def test_a_stale_pr_base_over_the_limit_does_not_file_when_main_moved(
        tmp_path, monkeypatch, capsys):
    """The case GRPH-2907 came from: base over, main's tip under.

    Sabotage: in `judge`, keep the base's `main_over_limit` (skip `_main_count`)
    and `create_item` is called here.
    """
    mod = _script()
    _origin, clone, stale, head, tip = _repos(tmp_path)
    monkeypatch.chdir(clone)
    # The PR base alone would file: that is the bug's precondition.
    assert mod.judge(stale, head, mod.load_sharding(), main=stale)["main_over_limit"]
    calls = _run(mod, monkeypatch, clone, ["--base", stale, "--head", head])
    assert "create_item" not in calls
    out = capsys.readouterr().out
    # The PR's own new file is still named against the PR base.
    assert "tests/test_added_by_pr.py" in out
    assert "test_old_" not in out
    verdict = mod.judge(stale, head, mod.load_sharding(), main=tip)
    assert verdict["main_judged"] is True
    assert verdict["main_over_limit"] is False
    assert verdict["new_unweighted"] == ["tests/test_added_by_pr.py"]


def test_a_main_tip_over_the_limit_still_files_the_one_item(tmp_path, monkeypatch, capsys):
    mod = _script()
    origin, clone, stale, head, _tip = _repos(tmp_path)
    # Main goes back over the limit after the refresh.
    _commit_tree(origin, [f"test_new_{i}.py" for i in range(26)], {}, "regress")
    calls = _run(mod, monkeypatch, clone, ["--base", stale, "--head", head])
    assert calls == ["create_item"]
    out = capsys.readouterr().out
    assert "Refresh item: GRPH-77" in out
    assert "tests/test_added_by_pr.py" in out


def test_an_unreadable_main_tip_files_nothing_and_says_so(tmp_path, monkeypatch, capsys):
    """Even with the PR base over the limit and a stale `origin/main` present."""
    mod = _script()
    _origin, clone, stale, head, _tip = _repos(tmp_path)
    assert _g(clone, "rev-parse", "origin/main") == stale
    calls = _run(mod, monkeypatch, clone,
                 ["--base", stale, "--head", head, "--main-remote", "no-such-remote"])
    assert calls == []
    out = capsys.readouterr().out
    assert "Main was not judged" in out
    assert "No refresh item was looked up or filed" in out
    assert "tests/test_added_by_pr.py" in out


def test_a_failed_fetch_does_not_read_an_earlier_tip(tmp_path, monkeypatch):
    """A tip fetched by an earlier run is deleted before the next fetch."""
    mod = _script()
    _origin, clone, _stale, _head, tip = _repos(tmp_path)
    monkeypatch.chdir(clone)
    assert mod.fetch_main_tip("origin", "main") == (tip, None)
    sha, why = mod.fetch_main_tip("origin", "no-such-branch")
    assert sha is None and "no-such-branch" in why


def test_a_push_run_behind_mains_tip_files_nothing_when_the_tip_is_under(
        tmp_path, monkeypatch, capsys):
    """GRPH-3086: the run for an older main commit ends after the refresh landed.

    Sabotage: in `judge`, return the pushed tree's own verdict when `base` is empty
    and `create_item` is called here.
    """
    mod = _script()
    _origin, clone, stale, _head, _tip = _repos(tmp_path)
    monkeypatch.chdir(clone)
    # The pushed commit alone is over the limit: that is the bug's precondition.
    assert mod.judge("", stale, mod.load_sharding(), main=stale)["main_over_limit"]
    calls = _run(mod, monkeypatch, clone, ["--base", "", "--head", stale])
    assert "create_item" not in calls
    assert "Unweighted test file" not in capsys.readouterr().out


def test_a_push_run_files_when_mains_tip_is_over(tmp_path, monkeypatch, capsys):
    """The pushed commit is under the limit; main has since passed it again."""
    mod = _script()
    origin, clone, _stale, _head, tip = _repos(tmp_path)
    _commit_tree(origin, [f"test_new_{i}.py" for i in range(26)], {}, "regress")
    _g(clone, "fetch", "-q", "origin")
    calls = _run(mod, monkeypatch, clone, ["--base", "", "--head", tip])
    assert calls == ["create_item"]
    out = capsys.readouterr().out
    assert "Refresh item: GRPH-77" in out
    assert "waiting to land" not in out


def test_a_push_run_that_cannot_read_mains_tip_files_nothing(tmp_path, monkeypatch, capsys):
    mod = _script()
    _origin, clone, stale, _head, _tip = _repos(tmp_path)
    calls = _run(mod, monkeypatch, clone,
                 ["--base", "", "--head", stale, "--main-remote", "no-such-remote"])
    assert calls == []
    assert "Main was not judged" in capsys.readouterr().out


def test_the_summary_says_a_finished_refresh_is_waiting_to_land(
        tmp_path, monkeypatch, capsys):
    mod = _script()
    _origin, clone, stale, _head, _tip = _repos(tmp_path)
    monkeypatch.chdir(clone)
    monkeypatch.setenv("GRAPHBAN_URL", "http://ledger.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(mod, "fetch_main_tip", lambda *a: (stale, None))
    monkeypatch.setattr(mod, "call_tool", lambda *a, **k: {
        "id": "GRPH-9", "status": "done", "created": False})
    assert mod.main(["--base", "", "--head", stale]) == 0
    assert "GRPH-9 is done and waiting to land on main" in capsys.readouterr().out
