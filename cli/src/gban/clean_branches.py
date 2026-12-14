"""The branch rule of `gban clean`: which local branches are safe to remove.

Pure classification over git facts plus a pull-request map the caller fetched from the
forge. Nothing here deletes a branch; the caller acts on the `removable` decisions.
Local-only branches (no copy on any remote) are never removable by this module's callers:
they are listed with age and last commit so a person decides.
"""
from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from typing import Mapping, Sequence

REMOVABLE = "removable"
KEPT = "kept"

R_ANCESTOR = "ancestor of remote base"
R_MERGED_PR = "merged pull request"
R_CHECKED_OUT = "checked out in a worktree"
R_OPEN_PR = "open pull request"
R_BEYOND = "local commits beyond merged PR"
R_CLOSED_PR = "pull request closed without merging"
R_NO_PR = "no pull request"
R_FORGE_UNREADABLE = "forge unreadable"


class ForgeError(RuntimeError):
    """The forge could not be read (non-zero exit, authentication, or network)."""


@dataclass(frozen=True)
class PullRequest:
    head_ref: str  # branch name
    state: str  # OPEN | MERGED | CLOSED
    head_sha: str


@dataclass(frozen=True)
class Decision:
    name: str
    tip: str
    action: str  # REMOVABLE | KEPT
    reason: str
    local_only: bool
    age_days: int
    last_commit: str


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


def _out(repo: str, *args: str) -> str:
    done = _git(repo, *args)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def is_ancestor(repo: str, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def checked_out_branches(repo: str) -> set[str]:
    """Branches checked out in any worktree, the main checkout included."""
    names: set[str] = set()
    for line in _out(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("branch refs/heads/"):
            names.add(line[len("branch refs/heads/"):])
    return names


def remote_branch_names(repo: str) -> set[str]:
    """Branch names that have a copy on any remote (remote-tracking refs, HEAD excluded)."""
    names: set[str] = set()
    for ref in _out(repo, "for-each-ref", "--format=%(refname)", "refs/remotes").splitlines():
        parts = ref[len("refs/remotes/"):].split("/", 1)
        if len(parts) == 2 and parts[1] != "HEAD":
            names.add(parts[1])
    return names


def classify_branches(
    repo: str,
    base_ref: str,
    prs: Mapping[str, Sequence[PullRequest]],
    now: float | None = None,
    forge_failure: str | None = None,
) -> list[Decision]:
    """Decide removable/kept for every local branch, with the reason."""
    now = time.time() if now is None else now
    worktrees = checked_out_branches(repo)
    remote = remote_branch_names(repo)
    rows = _out(
        repo, "for-each-ref",
        "--format=%(refname:short)%09%(objectname)%09%(committerdate:unix)%09%(subject)",
        "refs/heads",
    ).splitlines()
    decisions: list[Decision] = []
    for row in rows:
        name, tip, stamp, subject = (row.split("\t", 3) + ["", "", "", ""])[:4]
        local_only = name not in remote
        age = max(0, int((now - float(stamp or 0)) // 86400))
        action, reason = _decide(repo, base_ref, name, tip, worktrees, prs.get(name, ()), forge_failure)
        decisions.append(Decision(name, tip, action, reason, local_only, age, subject))
    return decisions


def _decide(repo, base_ref, name, tip, worktrees, branch_prs, forge_failure=None) -> tuple[str, str]:
    if name in worktrees:
        return KEPT, R_CHECKED_OUT
    # Merged by ancestry: removable whatever the pull request state.
    if is_ancestor(repo, tip, base_ref):
        return REMOVABLE, R_ANCESTOR
    if forge_failure is not None:
        # Without pull-request state a squash merge cannot be told from unmerged work.
        return KEPT, f"{R_FORGE_UNREADABLE}: {forge_failure}"
    if any(pr.state == "OPEN" for pr in branch_prs):
        return KEPT, R_OPEN_PR
    merged = [pr for pr in branch_prs if pr.state == "MERGED"]
    if merged:
        for pr in merged:
            if tip == pr.head_sha or is_ancestor(repo, tip, pr.head_sha):
                return REMOVABLE, R_MERGED_PR
        return KEPT, R_BEYOND
    if branch_prs:
        return KEPT, R_CLOSED_PR
    return KEPT, R_NO_PR


def removable(decisions: Sequence[Decision]) -> list[Decision]:
    """Removable decisions; a local-only branch is never among them."""
    return [d for d in decisions if d.action == REMOVABLE and not d.local_only]


def local_only_listing(decisions: Sequence[Decision]) -> list[Decision]:
    """Branches with no remote copy, for the person to decide (git branch -D stays manual)."""
    return [d for d in decisions if d.local_only]


def fetch_pull_requests(repo: str, runner=subprocess.run) -> dict[str, list[PullRequest]]:
    """Pull requests by head branch, read through `gh`.

    A call that succeeds with zero rows returns {} (no pull requests). Only a failed call
    raises ForgeError.
    """
    try:
        done = runner(
            ["gh", "pr", "list", "--state", "all", "--limit", "10000",
             "--json", "headRefName,state,headRefOid"],
            cwd=repo, capture_output=True, text=True, check=False,
        )
    except OSError as exc:
        raise ForgeError(f"gh could not run: {exc}") from exc
    if done.returncode != 0:
        raise ForgeError(f"gh pr list exited {done.returncode}: {(done.stderr or '').strip()}")
    try:
        rows = json.loads(done.stdout or "[]")
    except ValueError as exc:
        raise ForgeError(f"gh pr list returned unreadable output: {exc}") from exc
    prs: dict[str, list[PullRequest]] = {}
    for row in rows:
        prs.setdefault(row["headRefName"], []).append(
            PullRequest(row["headRefName"], row["state"], row.get("headRefOid", ""))
        )
    return prs


def classify_with_forge(
    repo: str, base_ref: str, fetch=fetch_pull_requests, now: float | None = None
) -> tuple[list[Decision], str | None]:
    """Classify using the forge; on forge failure return ancestor-only decisions plus the failure text."""
    try:
        prs = fetch(repo)
    except ForgeError as exc:
        failure = str(exc)
        return classify_branches(repo, base_ref, {}, now, forge_failure=failure), failure
    return classify_branches(repo, base_ref, prs, now), None
