"""An old head's failed suite_green is not the verdict on a branch that has moved (GRPH-2581).

GRPH-2562 was red at commit A. The builder pushed B, a descendant, and sent the item
back to review. No PR had B as its head, so the rollup named no head, and the gate
asked the ledger about the newest attestation — A. The failed suite_green there
reopened the item. Every new head got the same answer.

The head asked about is the branch tip, or the newest `gbfleet: head is` note.
A failed suite_green on a head the branch has moved past does not bounce or reopen.
A tip no PR carries is opened when this box can open one, before the row is waited
on. When it cannot, the wait is `review_waits_on_pr`, once per head.

Sabotage: make `ledger_ci` fall back to `current_head` (the newest attestation
commit) when GitHub named no head. The moved-branch test then blocks the row and
calls `bounce` or `update_item` with `status=next`.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from gbfleet import propose, until, until_merge
from gbfleet import worktree as wt_mod
from gbfleet.until import _ci_attested
from gbfleet.until_review import ledger_ci

BRANCH = "gb/line-412"

#: The real reader, taken before `conftest.no_asking_the_real_forge_about_a_pr` pins it
#: (GRPH-2831). The two tests that fake `propose._gh` put it back: they pin the read itself.
REAL_PR_HEAD_STATE = propose.pr_head_state


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return (done.stdout or "").strip()


def _commit(repo: Path, message: str) -> str:
    (repo / "work.txt").write_text(message + "\n", encoding="utf-8")
    _git(repo, "add", "work.txt")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _red(commit: str) -> dict:
    return {"kind": "attestation", "adapter": "github-actions", "commit": commit,
            "predicates": [{"name": "suite_green", "passed": False,
                            "detail": "failing jobs: windows-fleet"}]}


class _Planner:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}

    def post_observation(self, **args):
        self.calls.append(("post_observation", args))
        return {}


def _events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    return seen


def _unknown(monkeypatch):
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *_a: ("unknown", "", ""))
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *_a: "")


def _reopened(planner: _Planner) -> list[tuple[str, dict]]:
    return [c for c in planner.calls
            if c[0] == "bounce" or (c[0] == "update_item" and c[1].get("status") == "next")]


def test_a_build_outcome_head_is_not_answered_by_the_old_attestation():
    """No clone tip to read. The newest `gbfleet: head is` note is the head, not A."""
    old = "a" * 40
    new = "b" * 40
    row = {"id": "GRPH-2562", "branch": BRANCH, "evidence": [
        _red(old),
        {"kind": "note", "detail": (
            "gbfleet: build outcome: committed — the child committed its work; "
            f"gbfleet: head is {new}")},
    ]}
    assert ledger_ci(row) == ("waiting", "")


def test_old_red_does_not_reopen_a_branch_that_moved(git_repo: Path, monkeypatch):
    """Failed suite_green at A, branch tip at B, no PR. Not blocked, no bounce, no reopen.

    This repo has no origin, so the box cannot open the PR. The wait names
    `review_waits_on_pr` for B, once.
    """
    _unknown(monkeypatch)
    seen = _events(monkeypatch)
    _git(git_repo, "checkout", "-q", "-b", BRANCH)
    old = _commit(git_repo, "red head")
    new = _commit(git_repo, "moved head")
    assert _git(git_repo, "merge-base", "--is-ancestor", old, new) == ""
    row = {"id": "GRPH-2562", "branch": BRANCH, "evidence": [_red(old)]}
    planner = _Planner()
    logged: set = set()
    ready, waiting, blocked = _ci_attested(
        [row], git_repo, logged, planner=planner, agent_id="GRPH-P1", base="main")
    assert blocked == [] and ready == [] and waiting == [row]
    assert _reopened(planner) == []
    assert "review_ci_red" not in [ev for ev, _ in seen]
    pr_waits = [(ev, kw) for ev, kw in seen if ev == "review_waits_on_pr"]
    assert len(pr_waits) == 1
    assert pr_waits[0][1]["commit"] == new
    assert old[:12] not in pr_waits[0][1]["detail"]
    again_ready, again_waiting, again_blocked = _ci_attested(
        [row], git_repo, logged, planner=planner, agent_id="GRPH-P1", base="main")
    assert again_blocked == [] and again_ready == [] and again_waiting == [row]
    assert _reopened(planner) == []
    assert [ev for ev, _ in seen if ev == "review_waits_on_pr"] == ["review_waits_on_pr"]


def _pr_json(*, mergeable: str, status: str, oid: str) -> str:
    """A PR that exists, with a commit and an update from this moment."""
    when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({
        "mergeable": mergeable,
        "mergeStateStatus": status,
        "headRefOid": oid,
        "baseRefName": "main",
        "statusCheckRollup": [],
        "updatedAt": when,
        "commits": [{"oid": oid, "committedDate": when}],
    })


def _gh_after_open(steps: list[str], body: str):
    """`pr view` only after the PR is opened.

    Login is `gh_logged_in`, once per run, not a `propose._gh` call (GRPH-2635).
    The merge-state read is `gh pr view`. Before `propose` the pull request
    does not exist, so that call is not a read of it (GRPH-2591).
    """

    def gh(repo, *args, **_k):
        if "propose" not in steps:
            assert args[:2] == ("auth", "status"), args
            return subprocess.CompletedProcess(["gh", *args], 0, "", "")
        steps.append("pr_view")
        assert args[:3] == ("pr", "view", BRANCH), args
        return subprocess.CompletedProcess(["gh", *args], 0, body, "")

    return gh


def test_a_box_that_can_open_a_pr_does_so_before_the_wait(git_repo: Path, monkeypatch):
    """The PR for the new head is opened before the merge-state read and the wait.

    A clean PR just opened still waits. The read is `gh pr view` and it follows
    `propose`: before that, the branch has no pull request.
    """
    _unknown(monkeypatch)
    _events(monkeypatch)
    steps: list[str] = []
    real_emit = until.observe.emit

    def emit(ev, **kw):
        steps.append(ev)
        real_emit(ev, **kw)

    monkeypatch.setattr(until.observe, "emit", emit)
    _git(git_repo, "checkout", "-q", "-b", BRANCH)
    old = _commit(git_repo, "red head")
    _commit(git_repo, "moved head")
    _git(git_repo, "remote", "add", "origin", "https://example.invalid/acme/widget.git")
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(wt_mod, "gh_logged_in", lambda _repo: True)
    monkeypatch.setattr(propose, "pr_head_state", REAL_PR_HEAD_STATE)
    monkeypatch.setattr(propose, "_gh", _gh_after_open(
        steps, _pr_json(mergeable="MERGEABLE", status="CLEAN", oid="c" * 40)))

    def opened(*_a, **_k):
        steps.append("propose")
        return propose.Proposed(branch=BRANCH, url="https://example.invalid/acme/widget/pull/9",
                                ok=True)

    monkeypatch.setattr(propose, "propose", opened)
    row = {"id": "GRPH-2562", "branch": BRANCH, "evidence": [_red(old)]}
    planner = _Planner()
    ready, waiting, blocked = _ci_attested(
        [row], git_repo, set(), planner=planner, agent_id="GRPH-P1", base="main")
    assert blocked == [] and ready == [] and waiting == [row]
    assert _reopened(planner) == []
    assert steps.index("propose") < steps.index("pr_view") < steps.index("review_waits_on_ci")
    assert steps.count("pr_view") == 1
    assert "review_waits_on_pr" not in steps
    assert any(tool == "post_observation" and args.get("url", "").endswith("/pull/9")
               for tool, args in planner.calls)


def test_a_pr_opened_for_the_new_head_bounces_when_it_is_dirty(git_repo: Path, monkeypatch):
    """After the open, a DIRTY merge state bounces on this pass. The CI wait is not logged.

    Sabotage: drop the `_release_if_ci_will_not_run` call after the open. This row
    waits (`review_waits_on_ci`) and `pr_view` never happens.
    """
    _unknown(monkeypatch)
    steps: list[str] = []
    real_emit = until.observe.emit

    def emit(ev, **kw):
        steps.append(ev)
        real_emit(ev, **kw)

    monkeypatch.setattr(until.observe, "emit", emit)
    _git(git_repo, "checkout", "-q", "-b", BRANCH)
    old = _commit(git_repo, "red head")
    _commit(git_repo, "moved head")
    _git(git_repo, "remote", "add", "origin", "https://example.invalid/acme/widget.git")
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(wt_mod, "gh_logged_in", lambda _repo: True)
    monkeypatch.setattr(propose, "rebase_conflicts", lambda *a, **k: ["web/src/App.tsx"])
    monkeypatch.setattr(propose, "pr_head_state", REAL_PR_HEAD_STATE)
    monkeypatch.setattr(propose, "_gh", _gh_after_open(
        steps, _pr_json(mergeable="CONFLICTING", status="DIRTY", oid="d" * 40)))

    def opened(*_a, **_k):
        steps.append("propose")
        return propose.Proposed(branch=BRANCH, url="https://example.invalid/acme/widget/pull/9",
                                ok=True)

    monkeypatch.setattr(propose, "propose", opened)
    row = {"id": "GRPH-2562", "branch": BRANCH, "evidence": [_red(old)]}
    planner = _Planner()
    ready, waiting, blocked = _ci_attested(
        [row], git_repo, set(), planner=planner, agent_id="GRPH-P1", base="main")
    assert ready == [] and waiting == [] and blocked == [row]
    bounce = [args for tool, args in planner.calls if tool == "bounce"]
    assert len(bounce) == 1
    assert "behind origin/main with conflicts; the child resolves them first" in bounce[0]["reason"]
    assert "web/src/App.tsx" in bounce[0]["reason"]
    assert bounce[0].get("kind") == "defect"
    assert steps.index("propose") < steps.index("pr_view") < steps.index("review_pr_conflict")
    assert "review_waits_on_ci" not in steps


def test_a_red_suite_green_on_the_branch_tip_still_goes_back(git_repo: Path, monkeypatch):
    """The tip itself failed. That is still red, and the row goes back to its builder."""
    _unknown(monkeypatch)
    _git(git_repo, "checkout", "-q", "-b", BRANCH)
    tip = _commit(git_repo, "still red")
    row = {"id": "GRPH-2562", "branch": BRANCH, "evidence": [_red(tip)], "bounce_reason": ""}
    planner = _Planner()
    ready, waiting, blocked = _ci_attested(
        [row], git_repo, set(), planner=planner, agent_id="GRPH-P1", base="main")
    assert ready == [] and waiting == [] and blocked == [row]
    assert any(tool == "bounce" for tool, _ in planner.calls)
