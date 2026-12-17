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

import subprocess
from pathlib import Path

from gbfleet import propose, until, until_merge
from gbfleet.until import _ci_attested
from gbfleet.until_review import ledger_ci

BRANCH = "gb/line-412"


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


def test_a_box_that_can_open_a_pr_does_so_before_the_wait(git_repo: Path, monkeypatch):
    """The PR for the new head is opened before the row is waited on, and it is not reopened."""
    _unknown(monkeypatch)
    seen = _events(monkeypatch)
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

    def gh(repo, *args, **_k):
        assert args[:2] == ("auth", "status")
        return subprocess.CompletedProcess(["gh", *args], 0, "", "")

    monkeypatch.setattr(propose, "_gh", gh)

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
    assert steps.index("propose") < steps.index("review_waits_on_ci")
    assert "review_waits_on_pr" not in steps
    assert any(tool == "post_observation" and args.get("url", "").endswith("/pull/9")
               for tool, args in planner.calls)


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
