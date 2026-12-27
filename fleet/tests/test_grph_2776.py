"""GRPH-2776: two clones must not mint the same branch, and a merged PR is not
the PR for commits that landed after it.

Every drain on one machine used the same host id, so each clone counted
``gb/wave-<host>-<n>`` on its own and a later drain continued a branch whose
only PR had already merged. The item then sat in review with ``pr`` null while
the drain logged ``review_waits_on_ci``.

Sabotage, each against this file:

(a) ``qualify_host`` returns the host unchanged: both plans name
    ``gb/wave-<host>-1``.
(b) ``_moved_past_merged`` returns False: the branch past #3608 is skipped as
    already merged and ``pr create`` is not called.
(c) the ci-held loop appends every kept row to ``kept_held``: the drain logs
    ``review_waits_on_ci`` for a row whose ``pr`` is null.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import propose as propose_mod
from gbfleet import until as until_mod

from tests.test_review_skipped_ci_wait import CI_WAIT, _go, _row

HOST = "81b7ab9d21fb6412"
# Captured before a test replaces `subprocess.run` with a `gh` stub. The stub
# patches the module, so a git call that goes back through `subprocess.run`
# recurses.
_REAL_RUN = subprocess.run


class _Planner:
    def __init__(self, clusters):
        self.clusters = clusters

    def call(self, tool, **kw):
        if tool == "collision_clusters":
            return {"clusters": self.clusters, "total": len(self.clusters)}
        return {}


def _git(cwd: Path, *args: str) -> str:
    return _REAL_RUN(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def _init(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    _git(path, "commit", "-q", "--allow-empty", "-m", "base")
    return path


def test_two_clone_plans_with_one_host_cut_disjoint_branches(tmp_path: Path):
    """Two ``until`` plans, one host id, two clones. Sabotage (a)."""
    left = _init(tmp_path / "clone-a")
    right = _init(tmp_path / "clone-b")
    planner = _Planner([{"items": ["GRPH-2768"], "areas": ["fleet/"]}])

    a = until_mod.plan(planner, None, 4, repo=left, host=HOST, wave="wave")
    b = until_mod.plan(planner, None, 4, repo=right, host=HOST, wave="wave")

    assert a["branches"] and b["branches"]
    assert set(a["branches"]).isdisjoint(set(b["branches"]))
    assert a["branches"] != b["branches"]
    assert all(name.startswith(f"gb/wave-{HOST}") for name in a["branches"] + b["branches"])
    assert a["branches"][0].endswith("-1") and b["branches"][0].endswith("-1")


class _Gh:
    """``gh`` for pull requests, the real ``git`` for ancestry."""

    def __init__(self, listed):
        self.listed = listed
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd=None, capture_output=True, text=True, timeout=None, **kw):
        if argv and argv[0] == "git":
            return _REAL_RUN(
                argv, cwd=cwd, capture_output=capture_output, text=text, timeout=timeout, **kw)
        self.calls.append(list(argv))
        verb = " ".join(argv[1:3])
        if verb == "pr view":
            return subprocess.CompletedProcess(argv, 1, "", "no pull requests found")
        if verb == "pr list":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.listed), "")
        if verb == "pr create":
            return subprocess.CompletedProcess(argv, 0, "https://github.com/o/r/pull/3622\n", "")
        if verb == "api --include" and "pulls" in " ".join(argv):
            # GRPH-2635: the merged listing is a conditional REST GET of closed pulls.
            merged = [row for row in self.listed if row.get("state") == "MERGED"]
            return subprocess.CompletedProcess(argv, 0, json.dumps(merged), "")
        raise AssertionError(f"unexpected gh call: {argv}")


def _branch_past_a_merge(tmp_path: Path) -> tuple[Path, str, str]:
    """``gb/wave-<host>-70`` with two commits. The first is what #3608 merged."""
    repo = _init(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", f"gb/wave-{HOST}-70")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "GRPH-2761: the work that merged")
    merged = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "GRPH-2768: commits after the merge")
    return repo, merged, _git(repo, "rev-parse", "HEAD")


def test_a_branch_past_its_merged_pr_opens_a_new_one(tmp_path: Path, monkeypatch):
    """#3608 merged the old tip. New commits on the same name need their own PR.

    The merged head is an ancestor, so the name-reuse check still calls it this
    branch's PR. Sabotage (b): treating that as "already merged" opens nothing.
    """
    repo, merged, head = _branch_past_a_merge(tmp_path)
    fake = _Gh([{
        "url": "https://github.com/o/r/pull/3608", "state": "MERGED", "number": 3608,
        "headRefOid": merged,
    }])
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", fake)

    got = propose_mod.propose(
        repo, f"gb/wave-{HOST}-70", "main", title="GRPH-2768", body="b", head=head)

    assert got.ok and got.url.endswith("/pull/3622"), got.reason
    assert any(c[1:3] == ["pr", "create"] for c in fake.calls)
    assert "already merged" not in (got.reason or "")


def test_a_merged_pr_at_this_tip_is_still_not_a_sibling(tmp_path: Path, monkeypatch):
    """The same commit does not get a second PR (GRPH-1031). Sabotage is the
    opposite of (b): ``_moved_past_merged`` returning True here opens /pull/3622."""
    repo, merged, _head = _branch_past_a_merge(tmp_path)
    _git(repo, "reset", "-q", "--hard", merged)
    fake = _Gh([{
        "url": "https://github.com/o/r/pull/3608", "state": "MERGED", "number": 3608,
        "headRefOid": merged,
    }])
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", fake)

    got = propose_mod.propose(
        repo, f"gb/wave-{HOST}-70", "main", title="t", body="b", head=merged)

    assert got.skipped and "already merged as PR #3608" in got.reason
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls)


def test_a_review_row_with_no_pr_is_not_reported_as_waiting_on_ci(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """GRPH-2768 sat in review with ``pr`` null and ``head_commit`` null. The
    drain logged ``review_waits_on_ci`` and CI never ran. Sabotage (c)."""
    row = _row(CI_WAIT, CI_WAIT)
    row["pr"] = None
    row["head_commit"] = ""

    result, roles = _go(git_repo, tmp_path, scripts, state, [row])

    assert roles == []
    assert result.reason == "idle-with-waits"
    said = list(result.waits) + list(result.wave.review_waits)
    assert said
    assert not any("review_waits_on_ci" in w for w in said)
    assert any("review_waits_on_pr" in w and "gb/x" in w and "missing pull request" in w
               for w in said)
