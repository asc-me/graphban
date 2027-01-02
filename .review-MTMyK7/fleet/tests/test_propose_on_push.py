"""A running child's own push opens the draft PR (GRPH-2758).

**What went wrong.** A migration item cannot move to review without `suite_green` at
its head or a full local Postgres receipt. CI runs only on a pull request. The
supervisor opened that PR only when the child EXITED. So a child that pushed and
waited watched a CI run that could not start until its wall clock, or spent ~38
minutes rerunning the full suite locally that CI would run again on the PR.

**What these pin.** A supervised child that pushes while it still holds the claim
gets a draft PR before it exits; a migration item is told on the item to wait for
`suite_green`; a child that never pushed is still proposed at reap; a committed
but unpushed head opens nothing; an undeclared file withholds the draft.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet import worktree as wt
from gbfleet.client import Graphban
from gbfleet.spawn import Child
from gbfleet.supervisor import Limits, Wave, watch_tick

KEY = "gbk_test"
ITEM = "GRPH-2758"
PR_URL = "https://github.com/o/r/pull/2758"
PLANNER = frozenset({
    "fleet_status", "propose_allocation", "search_items", "get_item_details",
    "update_item", "get_rule_toggles",
})


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


class _Live:
    pid = 4242
    returncode = None

    def poll(self):
        return None


class _Dead:
    pid = 4242
    returncode = 0

    def poll(self):
        return 0


def _server(*, status: str = "in_progress", touchpoints: list[str] | None = None,
            notes: list | None = None, reads_items: bool = True) -> Graphban:
    """A fake ledger. `search_items` honours the status argument so an in_progress
    ask is not answered with a review row."""
    declared = list(touchpoints if touchpoints is not None else ["feature.py"])
    recorded = notes if notes is not None else []
    allowed = PLANNER if reads_items else frozenset({"fleet_status", "propose_allocation"})

    def handler(request: httpx.Request) -> httpx.Response:
        from conftest import telemetry_ack
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        name = body["params"]["name"]
        args = body["params"].get("arguments") or {}
        if name == "search_items":
            wanted = args.get("status") or status
            rows = []
            if wanted == status:
                rows = [{"id": ITEM, "title": "t", "status": status}]
            payload = {"results": rows, "fields": ["id", "title", "status"]}
        elif name == "get_item_details":
            payload = {"id": ITEM, "status": status, "touchpoints": declared,
                       "evidence": list(recorded)}
        elif name == "update_item":
            for entry in args.get("evidence") or []:
                recorded.append(entry)
            payload = {"id": ITEM, "status": status}
        elif name == "get_rule_toggles":
            payload = {"toggles": []}
        elif name == "propose_allocation":
            payload = {"workers": 0, "reviewers": 0, "mapping": [], "rationale": "none"}
        else:
            payload = {"agents": [], "presence_ttl_seconds": 150}
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body["id"],
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}],
                       "structuredContent": payload}})

    return Graphban("http://gb.invalid", KEY, allowed=allowed,
                    transport=httpx.MockTransport(handler))


def _propose_ok(monkeypatch, calls: list | None = None):
    opened = calls if calls is not None else []

    def fake(repo, branch, base, *, title, body, head="", items=(), tasks=()):
        opened.append({"branch": branch, "head": head, "items": list(items)})
        return propose_mod.Proposed(branch=branch, url=PR_URL, ok=True)

    monkeypatch.setattr(propose_mod, "propose", fake)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    return opened


@pytest.fixture
def pushed(git_repo: Path, tmp_path: Path):
    """A running child whose branch carries one declared commit, already on origin."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "main")

    tree = wt.create(git_repo, tmp_path / "kid", wave="w", agent_id="A1")
    (tree.path / "feature.py").write_text("print('the work')\n", encoding="utf-8")
    _git(tree.path, "add", "-A")
    _git(tree.path, "commit", "-qm", "GRPH-2758: the work CI needs a PR to run on")
    head = _git(tree.path, "rev-parse", "HEAD")
    _git(tree.path, "push", "-q", "origin", tree.branch)

    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=time.monotonic(), log_dir=log_dir,
                  seat_id="seat-1", held_items=[ITEM])
    return child, bare, head, tree


@pytest.fixture
def committed(git_repo: Path, tmp_path: Path):
    """A running child that committed and has not pushed."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "main")

    tree = wt.create(git_repo, tmp_path / "kid", wave="w", agent_id="A1")
    (tree.path / "feature.py").write_text("print('the work')\n", encoding="utf-8")
    _git(tree.path, "add", "-A")
    _git(tree.path, "commit", "-qm", "GRPH-2758: committed, not pushed")
    head = _git(tree.path, "rev-parse", "HEAD")

    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=time.monotonic(), log_dir=log_dir,
                  seat_id="seat-1", held_items=[ITEM])
    return child, bare, head, tree


def test_a_supervised_child_push_opens_a_pr_before_the_child_exits(pushed, monkeypatch):
    """THE CRITERION. The child is still running and still holds the claim when the
    draft exists. Before this, the PR waited for reap, so CI could not start.

    Sabotage: drop `_propose_on_push` from `watch_tick` and this fails, with the
    child still alive and `wave.proposed` empty.
    """
    child, _bare, head, _tree = pushed
    opened = _propose_ok(monkeypatch)
    notes: list = []
    wave = Wave()

    watch_tick(wave, [child], Limits(), _server(notes=notes), debug=False)

    assert child.running, "the child must still be alive — that is the case reap never reached"
    assert opened, "a child's push opened no PR"
    assert opened[0]["branch"] == child.branch
    got = wave.proposed.get(child.branch)
    assert got is not None and got.url == PR_URL
    assert wave.proposed_on_push[child.branch] == head


def test_a_migration_item_is_told_to_wait_for_suite_green(pushed, monkeypatch):
    """The child that pushed can see on its item that CI is running on this head."""
    child, _bare, head, _tree = pushed
    _propose_ok(monkeypatch)
    notes: list = []
    wave = Wave()
    client = _server(touchpoints=["feature.py", "backend/alembic/versions/0298_x.py"],
                     notes=notes)

    sup._propose_on_push(wave, [child], client)

    assert wave.proposed[child.branch].url == PR_URL
    texts = [n.get("detail", "") for n in notes]
    assert any("suite_green" in t and "full suite locally" in t for t in texts), texts
    assert any(head[:12] in t for t in texts), texts


def test_a_non_migration_item_is_not_told_to_skip_its_own_suite(pushed, monkeypatch):
    """The wait advice is for the class `build.engine_evidence` gates."""
    child, _bare, _head, _tree = pushed
    _propose_ok(monkeypatch)
    notes: list = []
    wave = Wave()

    sup._propose_on_push(wave, [child], _server(touchpoints=["feature.py"], notes=notes))

    assert wave.proposed[child.branch].url == PR_URL
    assert notes == []


def test_a_committed_but_unpushed_head_opens_no_pr(committed, monkeypatch):
    """The signal is the child's push, not the existence of commits."""
    child, _bare, _head, _tree = committed
    opened = _propose_ok(monkeypatch)
    wave = Wave()

    sup._propose_on_push(wave, [child], _server())

    assert opened == []
    assert child.branch not in wave.proposed
    assert child.branch not in wave.proposed_on_push


def test_an_undeclared_file_withholds_the_draft_on_push(pushed, monkeypatch):
    """Opening the draft without measuring would start CI on a branch reap would withhold."""
    child, _bare, _head, tree = pushed
    (tree.path / "stray.py").write_text("x = 1\n", encoding="utf-8")
    _git(tree.path, "add", "-A")
    _git(tree.path, "commit", "-qm", "undeclared stray")
    _git(tree.path, "push", "-q", "origin", tree.branch)
    opened = _propose_ok(monkeypatch)
    wave = Wave()

    sup._propose_on_push(wave, [child], _server(touchpoints=["feature.py"]))

    assert opened == []
    assert "stray.py" in (wave.undeclared.get(child.branch) or [])


def test_reap_still_proposes_when_the_child_never_pushed(committed, monkeypatch):
    """The ready-at-reap path: a child that committed, never pushed, then exited."""
    child, bare, head, _tree = committed
    child.process = _Dead()
    opened = _propose_ok(monkeypatch)
    wave = Wave()

    watch_tick(wave, [child], Limits(), _server(), debug=False)

    assert not child.running
    assert opened, "reap opened no PR for a child that never pushed"
    assert opened[0]["branch"] == child.branch
    assert wave.proposed[child.branch].url == PR_URL
    remote = subprocess.run(["git", "-C", str(bare), "rev-parse", child.branch],
                            capture_output=True, text=True)
    assert remote.returncode == 0
    assert remote.stdout.strip() == head


def test_watch_tick_calls_propose_on_push():
    """THE CALL. Sabotage: drop `_propose_on_push` from `watch_tick` and this fails.

    Read as AST, not as a substring: a commented-out call still contains the name.
    """
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(watch_tick))
    calls = [n.func.id for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    assert "_propose_on_push" in calls
    assert calls.index("_publish_in_review") < calls.index("_propose_on_push")


def _conflicting_trunk(tree, tmp_path: Path) -> str:
    """The trunk gains a `feature.py` of its own, so the pushed branch conflicts with it."""
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(tmp_path / "origin.git"),
                    str(other)], check=True)
    _git(other, "config", "user.email", "t@example.test")
    _git(other, "config", "user.name", "t")
    (other / "feature.py").write_text("print('the trunk')\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "the trunk adds it too")
    _git(other, "push", "-q", "origin", "main")
    _git(tree.path, "fetch", "-q", "origin")
    _git(tree.path, "remote", "set-head", "origin", "main")
    return _git(other, "rev-parse", "HEAD")


@pytest.mark.parametrize("resolved", [True, False])
def test_a_resumed_childs_push_is_not_judged_by_the_last_attempts_conflict(
        pushed, monkeypatch, tmp_path, resolved):
    """GRPH-2839. The branch is on the remote when the next child starts, so this ran at
    once with the last reap's conflict, and the send-back took the live child's claim.

    Resolved: the PR opens. Not resolved yet: no PR, and the child keeps its claim.
    Sabotage: drop `_behind_before_push_propose` from `_propose_on_push` and both fail.
    """
    child, _bare, _head, tree = pushed
    _conflicting_trunk(tree, tmp_path)
    opened = _propose_ok(monkeypatch)
    sent: list = []
    monkeypatch.setattr(sup, "_observe", lambda *a, **kw: sent.append(kw.get("kind")))
    wave = Wave()
    sup._note_staleness(wave, tree)
    assert child.branch in wave.behind_conflict
    if resolved:
        _git(tree.path, "merge", "-q", "-X", "ours", "origin/main")
        _git(tree.path, "push", "-q", "origin", tree.branch)

    sup._propose_on_push(wave, [child], _server())

    assert bool(opened) is resolved, wave.proposed.get(child.branch)
    assert "behind_conflict" not in sent
