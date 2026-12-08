"""`gban clean` — the worktree rule (GRPH-2354, PRD GRPH-P120 "Behaviour").

A worktree is removable when it has no uncommitted or untracked changes and either its HEAD is
detached at a commit reachable from the remote base, or its branch is removable under the branch
rule. The branch rule is a separate piece, so it arrives here as the `branch_removable` callable.

The in-use check **fails closed**: dirty, locked, in an agent scratchpad, named by the gbfleet
ledger as a live child's worktree, or undecidable all mean *keep*, and the reason says which.
Removal is `git worktree remove` (never `rm -rf`, never `--force`), and every worktree is
re-judged immediately before its removal.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Callable, Iterable

#: Built-in known agent scratchpad patterns, matched at-or-under the resolved path.
#: Claude Code keeps them at `<tmp>/claude-<uid>/<project>/<session>/scratchpad`.
def builtin_scratchpad_roots() -> list[str]:
    tmp = os.path.realpath(tempfile.gettempdir())
    # Match patterns only: nothing is created or written under these temp dirs.
    roots = {tmp, "/tmp", "/private/tmp", "/var/tmp"}  # nosec B108 - path patterns, no file IO
    return sorted(f"{r}/claude-*/**/scratchpad" for r in roots) + sorted(
        f"{r}/claude-*/scratchpad" for r in roots
    )


class InvalidScratchpadRoot(ValueError):
    """A `clean.scratchpad_roots` pattern is not a usable glob; stops the command before removal."""

    def __init__(self, pattern: object, why: str):
        super().__init__(f"invalid clean.scratchpad_roots pattern {pattern!r}: {why}")
        self.pattern = pattern


def validate_roots(patterns: Iterable[object]) -> list[str]:
    out: list[str] = []
    for p in patterns:
        if not isinstance(p, str) or not p.strip():
            raise InvalidScratchpadRoot(p, "must be a non-empty string")
        depth = 0
        for ch in p:
            if ch == "[":
                depth += 1
            elif ch == "]" and depth:
                depth -= 1
        if depth:
            raise InvalidScratchpadRoot(p, "unclosed '['")
        out.append(p.strip())
    return out


@dataclass(frozen=True)
class Worktree:
    path: str
    head: str = ""
    branch: str = ""  # short name, "" when detached
    detached: bool = False
    locked: bool = False
    bare: bool = False
    prunable: bool = False


@dataclass(frozen=True)
class Verdict:
    path: str
    removable: bool
    reason: str


def _git(repo: str | Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def list_worktrees(repo: str | Path) -> list[Worktree]:
    proc = _git(repo, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git worktree list failed")
    out: list[Worktree] = []
    for block in proc.stdout.strip().split("\n\n"):
        f: dict[str, str] = {}
        flags: set[str] = set()
        for line in block.splitlines():
            key, _, val = line.partition(" ")
            if key in ("locked", "prunable"):
                flags.add(key)
            f[key] = val
        if "worktree" not in f:
            continue
        ref = f.get("branch", "")
        out.append(
            Worktree(
                path=f["worktree"],
                head=f.get("HEAD", ""),
                branch=ref.removeprefix("refs/heads/"),
                detached="detached" in f or not ref,
                locked="locked" in flags,
                bare="bare" in f,
                prunable="prunable" in flags,
            )
        )
    return out


def in_scratchpad(path: str, roots: Iterable[str]) -> bool:
    """True when the resolved `path` is at or under any root glob (no mtime heuristics)."""
    resolved = os.path.realpath(path)
    candidates = []
    p = resolved
    while True:
        candidates.append(p)
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    for root in roots:
        for c in candidates:
            if fnmatchcase(c, root) or fnmatchcase(c, os.path.realpath(root) if "*" not in root else root):
                return True
    return False


def _dirty(path: str) -> str | None:
    """Why the status cannot be called clean, or None when it is clean."""
    proc = _git(path, "status", "--porcelain", "--untracked-files=all")
    if proc.returncode != 0:
        return "could not read git status"
    return "has uncommitted or untracked changes" if proc.stdout.strip() else None


def judge(
    wt: Worktree,
    *,
    repo: str | Path,
    base_ref: str,
    roots: Iterable[str],
    live_paths: Iterable[str] = (),
    branch_removable: Callable[[str], bool] | None = None,
    is_main: bool = False,
) -> Verdict:
    """One worktree, one verdict. Anything undecidable is a keep with its reason."""
    path = wt.path
    if is_main:
        return Verdict(path, False, "main worktree")
    if wt.bare:
        return Verdict(path, False, "bare repository")
    if wt.locked:
        return Verdict(path, False, "locked")
    if not os.path.isdir(path):
        return Verdict(path, False, "path missing; cannot check it (try git worktree prune)")
    if in_scratchpad(path, roots):
        return Verdict(path, False, "in an agent scratchpad")
    resolved = os.path.realpath(path)
    if resolved in {os.path.realpath(p) for p in live_paths}:
        return Verdict(path, False, "live child worktree named by the gbfleet ledger")
    why = _dirty(path)
    if why:
        return Verdict(path, False, why)
    if wt.detached:
        if not wt.head:
            return Verdict(path, False, "cannot read HEAD")
        proc = _git(repo, "merge-base", "--is-ancestor", wt.head, base_ref)
        if proc.returncode == 0:
            return Verdict(path, True, "detached at a commit on the remote base")
        if proc.returncode == 1:
            return Verdict(path, False, "detached at a commit not on the remote base")
        return Verdict(path, False, f"cannot decide: {base_ref} unreadable")
    if branch_removable is None:
        return Verdict(path, False, "cannot decide: no branch rule supplied")
    try:
        ok = branch_removable(wt.branch)
    except Exception as exc:  # fail closed
        return Verdict(path, False, f"cannot decide branch {wt.branch}: {exc}")
    if ok:
        return Verdict(path, True, f"branch {wt.branch} is removable")
    return Verdict(path, False, f"branch {wt.branch} is not removable")


def scan(
    repo: str | Path,
    *,
    base_ref: str,
    extra_roots: Iterable[object] = (),
    live_paths: Iterable[str] = (),
    branch_removable: Callable[[str], bool] | None = None,
) -> list[Verdict]:
    roots = builtin_scratchpad_roots() + validate_roots(extra_roots)
    wts = list_worktrees(repo)
    verdicts = []
    for i, wt in enumerate(wts):
        verdicts.append(
            judge(wt, repo=repo, base_ref=base_ref, roots=roots, live_paths=live_paths,
                  branch_removable=branch_removable, is_main=(i == 0))
        )
    return verdicts


def remove(
    repo: str | Path,
    path: str,
    *,
    base_ref: str,
    extra_roots: Iterable[object] = (),
    live_paths: Iterable[str] = (),
    branch_removable: Callable[[str], bool] | None = None,
) -> Verdict:
    """Re-judge `path` just before removing it; any change since the scan keeps it."""
    roots = builtin_scratchpad_roots() + validate_roots(extra_roots)
    wts = list_worktrees(repo)
    target = os.path.realpath(path)
    for i, wt in enumerate(wts):
        if os.path.realpath(wt.path) == target:
            v = judge(wt, repo=repo, base_ref=base_ref, roots=roots, live_paths=live_paths,
                      branch_removable=branch_removable, is_main=(i == 0))
            break
    else:
        return Verdict(path, False, "no longer a registered worktree")
    if not v.removable:
        return v
    proc = _git(repo, "worktree", "remove", wt.path)  # never --force, never rm -rf
    if proc.returncode != 0:
        return Verdict(path, False, f"git worktree remove refused: {proc.stderr.strip()}")
    return Verdict(path, True, "removed")
