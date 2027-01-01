"""GRPH-3722 — a batch child's later item is proposed, judged and unstuck on its own branch.

A batch worker builds the first item on the worktree's branch and every later item on a
branch of its own (`_batch_mate_branches`). `_propose_on_push` read only `child.branch`, so a
running child that pushed its second, migration, branch got no draft PR, CI never ran, and
the server refused `review` for a suite_green that could never arrive. `_exit_to_review` had
the same limit: it judged every held item by the first item's branch.

Sabotage, run against this file:
- make `_propose_on_push` read only `child.branch` again: the push test sees no draft PR for
  the later branch.
- make `_exit_to_review` group every item on `child.branch` again: the exit tests judge the
  later item by the first item's CI state and fail.
- drop `_ensure_pr_for_ci_wait`'s call from `_exit_to_review`: the wait test leaves no PR
  and no failure line for the pushed head.
- call `propose_branch` from `_ensure_pr_for_ci_wait` without measuring first (empty
  `wave.undeclared`): the undeclared-wait tests open a draft for the file outside the
  declaration. Gating only items already in `review`, or measuring only after
  `_exit_to_review` returns, leaves the same draft.
- drop the `opens_prs` return in `_ensure_pr_for_ci_wait`: a push-only exit calls
  the forge for the waiting branch and leaves no handoff line.
"""
from __future__ import annotations

import copy
import subprocess
import time
from pathlib import Path

import pytest

from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet import worktree as wt
from gbfleet.spawn import Child

MIGRATION = "backend/alembic/versions/0298_x.py"


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr}"
    return done.stdout.strip()


class _Live:
    pid = 4242
    returncode = None

    def poll(self):
        return None


class _Ledger:
    """Items by id: status, declaration, evidence, claim; records writes and observations."""

    allowed = frozenset({
        "search_items", "get_item_details", "update_item", "get_rule_toggles",
    })

    def __init__(self, rows: dict[str, dict]):
        self.rows = copy.deepcopy(rows)
        self.updates: list[dict] = []
        self.posts: list[dict] = []
        self.toggles: list[dict] = []

    def call(self, tool, **kw):
        if tool == "search_items":
            wanted = kw.get("status")
            return {"results": [
                {"id": item, "status": row["status"]}
                for item, row in self.rows.items()
                if not wanted or row["status"] == wanted
            ]}
        if tool == "get_item_details":
            return copy.deepcopy(self.rows[kw["id"]])
        if tool == "update_item":
            self.updates.append(kw)
            row = self.rows[kw["id"]]
            if kw.get("status"):
                row["status"] = kw["status"]
            for entry in kw.get("evidence") or []:
                row.setdefault("evidence", []).append(entry)
            return {"id": kw["id"], "status": row["status"]}
        if tool == "get_rule_toggles":
            return {"toggles": self.toggles}
        return {}

    def post_observation(self, **payload):
        self.posts.append(payload)
        return {"recorded": True}

    def post_attempt(self, **payload):
        return {"id": "attempt-1"}


@pytest.fixture
def batch(git_repo: Path, tmp_path: Path):
    """A running two-item batch child: GRPH-1 on the first branch, GRPH-2 on its own branch,
    both committed and pushed. GRPH-2 touches a migration."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "main")
    _git(git_repo, "fetch", "-q", "origin")
    _git(git_repo, "remote", "set-head", "origin", "main")

    tree = wt.create(git_repo, tmp_path / "kid", wave="w", agent_id="A1")
    cut = wt.cut_batch_branches(git_repo, tree.branch, tree.base, ["GRPH-1", "GRPH-2"])
    mate_branch = next(row.branch for row in cut if row.item == "GRPH-2")

    (tree.path / "feature.py").write_text("print('first')\n", encoding="utf-8")
    _git(tree.path, "add", "-A")
    _git(tree.path, "commit", "-qm", "GRPH-1: the first item")
    first_head = _git(tree.path, "rev-parse", "HEAD")
    _git(tree.path, "push", "-q", "origin", tree.branch)

    _git(tree.path, "switch", "-q", mate_branch)
    migration = tree.path / MIGRATION
    migration.parent.mkdir(parents=True, exist_ok=True)
    migration.write_text("# migration\n", encoding="utf-8")
    _git(tree.path, "add", "-A")
    _git(tree.path, "commit", "-qm", "GRPH-2: the migration")
    mate_head = _git(tree.path, "rev-parse", "HEAD")
    _git(tree.path, "push", "-q", "origin", mate_branch)

    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=time.monotonic(), log_dir=log_dir, seat_id="seat-1",
                  agent_id="GRPH-A1", assigned={"item": "GRPH-1", "state": "claimed"},
                  held_items=["GRPH-1", "GRPH-2"])
    child.batch = (("GRPH-1", "d1"), ("GRPH-2", "d2"))
    rows = {
        "GRPH-1": {"id": "GRPH-1", "status": "in_progress", "claimed_by": "GRPH-A1",
                   "touchpoints": ["feature.py"], "evidence": []},
        "GRPH-2": {"id": "GRPH-2", "status": "in_progress", "claimed_by": "GRPH-A1",
                   "touchpoints": [MIGRATION], "evidence": []},
    }
    return child, tree, mate_branch, first_head, mate_head, _Ledger(rows), bare


def _propose_ok(monkeypatch, *, fail: str = ""):
    opened: list[dict] = []

    def fake(repo, branch, base, *, title, body, head="", items=(), tasks=()):
        opened.append({"branch": branch, "head": head, "items": list(items)})
        if fail:
            return propose_mod.Proposed(branch=branch, reason=fail)
        return propose_mod.Proposed(
            branch=branch, url=f"https://github.com/o/r/pull/{len(opened)}", ok=True)

    monkeypatch.setattr(propose_mod, "propose", fake)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    return opened


def test_a_running_batch_child_pushing_its_second_branch_gets_a_draft_pr(
        batch, monkeypatch,
):
    """Acceptance: the migration item's own branch is proposed while the claim is held, once,
    and the first branch is still proposed as before."""
    child, tree, mate_branch, first_head, mate_head, ledger, _bare = batch
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave()

    sup._propose_on_push(wave, [child], ledger)

    assert [entry["branch"] for entry in opened] == [tree.branch, mate_branch]
    assert opened[0]["items"] == ["GRPH-1"]
    assert opened[1]["items"] == ["GRPH-2"]
    assert wave.proposed[tree.branch].url
    assert wave.proposed[mate_branch].url
    assert wave.proposed_on_push[tree.branch] == first_head
    assert wave.proposed_on_push[mate_branch] == mate_head
    notes = [e.get("detail", "") for e in ledger.rows["GRPH-2"].get("evidence") or []]
    assert any("suite_green" in n and mate_head[:12] in n for n in notes), notes
    assert not ledger.rows["GRPH-1"].get("evidence")

    sup._propose_on_push(wave, [child], ledger)
    assert len(opened) == 2, "the same branch/head opened a second PR"


def test_exit_moves_a_later_item_by_its_own_branch_ci_not_the_firsts(
        batch, monkeypatch,
):
    """Acceptance: the first branch is unknown and the later branch is green; the later
    item still moves to review, on its own branch."""
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    monkeypatch.setattr(
        sup.propose_mod, "ci_rollup",
        lambda repo, branch: (("green", mate_head, "") if branch == mate_branch
                              else ("unknown", "", "")))
    wave = sup.Wave()

    moved = sup._exit_to_review(wave, child, tree, ledger)

    assert moved == {"GRPH-2"}
    reviews = [u for u in ledger.updates if u.get("status") == "review"]
    assert [u["id"] for u in reviews] == ["GRPH-2"]
    detail = reviews[0]["evidence"][0]["detail"]
    assert mate_branch in detail and mate_head[:12] in detail


def test_exit_keeps_a_later_item_waiting_by_its_own_branch_ci_not_the_firsts(
        batch, monkeypatch,
):
    """Acceptance: the first branch is green and the later branch is not; the later item is
    kept waiting for CI at its own head, not moved to review on the first item's run."""
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    monkeypatch.setattr(
        sup.propose_mod, "ci_rollup",
        lambda repo, branch: (("green", _git(tree.repo, "rev-parse", tree.branch), "")
                              if branch == tree.branch
                              else ("unknown", mate_head, "")))
    waited: list[tuple] = []
    def _remember(wave, client, repo, branch, item_id, head, child=None):
        waited.append((item_id, branch, head))

    monkeypatch.setattr(sup, "_ensure_pr_for_ci_wait", _remember)
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-1", "GRPH-2"}
    reviews = [u for u in ledger.updates if u.get("status") == "review"]
    assert [u["id"] for u in reviews] == ["GRPH-1"]
    assert [w[0] for w in waited] == ["GRPH-2"]
    assert waited[0][1] == mate_branch and waited[0][2] == mate_head
    assert ledger.rows["GRPH-2"]["status"] == "in_progress"
    notes = [e.get("detail", "") for e in ledger.rows["GRPH-2"].get("evidence") or []]
    assert any(mate_head in n for n in notes), notes


def test_exit_with_a_waiting_pushed_item_and_no_pr_opens_one(batch, monkeypatch):
    """Acceptance: no PR carries the waiting item's head, so the draft is opened at exit."""
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    child.held_items = ["GRPH-2"]
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", mate_head, ""))
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-2"}
    assert [entry["branch"] for entry in opened] == [mate_branch]
    assert opened[0]["head"] == mate_head
    assert opened[0]["items"] == ["GRPH-2"]
    assert wave.proposed[mate_branch].url
    assert wave.failures == []


def test_exit_on_a_push_only_host_hands_the_pr_off(batch, monkeypatch):
    """A host measured as push-only does not call the forge from the CI-wait exit.

    Same wave as `test_exit_with_a_waiting_pushed_item_and_no_pr_opens_one`, with
    `capabilities=['push']`. The draft stays closed, the branch is handed to a host
    that declares gh, and one line names the item and that reason.

    Sabotage: drop the `opens_prs` return in `_ensure_pr_for_ci_wait` and this calls
    the forge for the mate branch.
    """
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    child.held_items = ["GRPH-2"]
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", mate_head, ""))
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave(capabilities=["push"])

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-2"}
    assert opened == []
    assert not (wave.proposed.get(mate_branch) and wave.proposed[mate_branch].url)
    assert wave.pr_handoff[mate_branch] == propose_mod.NO_GH_HANDOFF
    lines = [line for line in wave.failures if "GRPH-2" in line]
    assert len(lines) == 1
    assert mate_branch in lines[0] and mate_head[:12] in lines[0]
    assert "this host has no gh" in lines[0]
    assert ledger.rows["GRPH-2"]["status"] == "in_progress"


def test_exit_with_a_waiting_and_unproposable_item_logs_one_line_naming_it(
        batch, monkeypatch,
):
    """Acceptance: when the draft cannot be opened, one line names the item and the reason."""
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    child.held_items = ["GRPH-2"]
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", mate_head, ""))
    _propose_ok(monkeypatch, fail="gh refused the draft")
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-2"}
    lines = [line for line in wave.failures if "GRPH-2" in line]
    assert len(lines) == 1
    assert "gh refused the draft" in lines[0]
    assert mate_branch in lines[0] and mate_head[:12] in lines[0]


def _outside(ledger, item: str) -> None:
    """A migration-shaped declaration that covers none of the committed files.

    `alembic/versions/` still makes the item wait on CI. `other.py` covers neither
    `0298_x.py` nor `feature.py`.
    """
    ledger.rows[item]["touchpoints"] = ["backend/alembic/versions/other.py"]


def _refusal_lines(wave, item: str) -> list[str]:
    return [line for line in wave.failures if item in line]


def test_exit_refuses_a_waiting_mate_whose_commit_is_outside_its_declaration(
        batch, monkeypatch,
):
    """The missed push: CI is waiting, no PR exists, and the committed migration is not
    what the item declared. The draft stays closed and one line names the item and the file.

    This is the bounce of GRPH-3722: set GRPH-2's touchpoints to `other.py` before
    `_exit_to_review`. The committed `0298_x.py` is undeclared. Measuring only after exit,
    or only for an item already in review, still opens the draft.
    """
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    child.held_items = ["GRPH-2"]
    _outside(ledger, "GRPH-2")
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", mate_head, ""))
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-2"}
    assert opened == []
    assert not (wave.proposed.get(mate_branch) and wave.proposed[mate_branch].url)
    assert ledger.rows["GRPH-2"]["status"] == "in_progress"
    lines = _refusal_lines(wave, "GRPH-2")
    assert len(lines) == 1
    assert mate_branch in lines[0] and mate_head[:12] in lines[0]
    assert MIGRATION in lines[0]
    assert "declared touchpoint" in lines[0]
    held = [p for p in ledger.posts
            if p.get("item_id") == "GRPH-2" and p.get("kind") == "undeclared_held"]
    assert held and MIGRATION in held[0].get("reason", "")


def test_exit_refuses_a_waiting_lead_whose_commit_is_outside_its_declaration(
        batch, monkeypatch,
):
    """The same gate on the first item's branch. A fix that measures only a batch mate
    still opens a draft for `feature.py`."""
    child, tree, _mate_branch, first_head, _mate_head, ledger, _bare = batch
    child.held_items = ["GRPH-1"]
    _outside(ledger, "GRPH-1")
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", first_head, ""))
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-1"}
    assert opened == []
    assert ledger.rows["GRPH-1"]["status"] == "in_progress"
    lines = _refusal_lines(wave, "GRPH-1")
    assert len(lines) == 1
    assert tree.branch in lines[0] and first_head[:12] in lines[0]
    assert "feature.py" in lines[0]
    assert "declared touchpoint" in lines[0]


def test_exit_with_a_green_lead_refuses_the_undeclared_waiting_mate(batch, monkeypatch):
    """The lead is green and moves to review. The mate is still in progress, waiting on CI,
    with a commit outside its declaration. The review gate never sees it, and no draft opens."""
    child, tree, mate_branch, first_head, mate_head, ledger, _bare = batch
    _outside(ledger, "GRPH-2")
    monkeypatch.setattr(
        sup.propose_mod, "ci_rollup",
        lambda repo, branch: (("green", first_head, "") if branch == tree.branch
                              else ("unknown", mate_head, "")))
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-1", "GRPH-2"}
    assert [u["id"] for u in ledger.updates if u.get("status") == "review"] == ["GRPH-1"]
    assert ledger.rows["GRPH-2"]["status"] == "in_progress"
    assert opened == []
    lines = _refusal_lines(wave, "GRPH-2")
    assert len(lines) == 1
    assert MIGRATION in lines[0] and mate_branch in lines[0]


def test_exit_does_not_open_a_waiting_branch_it_cannot_measure(batch, monkeypatch):
    """An unreadable diff is not a clean declaration. The draft stays closed and the line
    says the touchpoints were not measured."""
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    child.held_items = ["GRPH-2"]
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", mate_head, ""))

    def _boom(wave, work):
        raise ValueError("diff unreadable")

    monkeypatch.setattr(sup, "_measure", _boom)
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-2"}
    assert opened == []
    lines = _refusal_lines(wave, "GRPH-2")
    assert len(lines) == 1
    assert "touchpoints not measured" in lines[0]
    assert mate_branch in lines[0] and mate_head[:12] in lines[0]


def test_exit_warn_still_opens_a_waiting_branch_outside_its_declaration(batch, monkeypatch):
    """`build.undeclared_files = warn` opens the draft and does not log a refusal."""
    child, tree, mate_branch, _first_head, mate_head, ledger, _bare = batch
    child.held_items = ["GRPH-2"]
    _outside(ledger, "GRPH-2")
    ledger.toggles = [{
        "rule_id": "build.undeclared_files",
        "on": True,
        "params": {"value": {"mode": "warn"}},
    }]
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", mate_head, ""))
    opened = _propose_ok(monkeypatch)
    wave = sup.Wave()

    kept = sup._exit_to_review(wave, child, tree, ledger)

    assert kept == {"GRPH-2"}
    assert [entry["branch"] for entry in opened] == [mate_branch]
    assert opened[0]["head"] == mate_head
    assert wave.proposed[mate_branch].url
    assert _refusal_lines(wave, "GRPH-2") == []
    warned = [p for p in ledger.posts if p.get("kind") == "undeclared_warned"]
    assert warned and MIGRATION in str(warned)
