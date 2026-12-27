"""`gban clean` — dry run and backup (GRPH-2355, PRD GRPH-P120 "Dry run and backup").

Wires the branch rule (`clean_branches`) and the worktree rule (`clean_worktrees`) into one
command. With no flags it is a dry run: it reads git, the forge and the gbfleet ledger, and
writes nothing — no ref, no worktree, no fetch. `apply=True` removes the candidates, in
this order:

1. every candidate branch (name and commit) and every candidate worktree is written to a
   backup file, flushed and fsynced. If that write fails, nothing is removed;
2. worktrees go through `clean_worktrees.remove`, which re-judges each one first;
3. branches are deleted with `git update-ref -d <ref> <sha>`, which only deletes a branch
   still at the commit the backup recorded. A branch checked out again since the scan is
   kept.

Restoring recreates branches only (`git branch <name> <sha>`); a removed worktree is re-made
with `git worktree add <path> <branch>` from the restored branch.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from gban import clean_branches as cb
from gban import clean_worktrees as cw
from gban.output import Detail, Output, Problem, Step, rows

RESTORE_HINT = "git branch <name> <sha>"
BACKUP_DIRNAME = "gban-clean"


class CleanError(RuntimeError):
    """The command stops; nothing has been removed."""


class BackupFailed(CleanError):
    """The backup could not be written and flushed, so nothing was removed."""


@dataclass
class Plan:
    repo: str
    base_ref: str
    branches: list[cb.Decision]
    worktrees: list[cw.Verdict]
    #: Branches freed by removing their worktree, removable under the branch rule once the
    #: checkout is gone. Name -> tip.
    freed: dict[str, str] = field(default_factory=dict)
    forge_failure: str | None = None
    ledger_failure: str | None = None

    def branch_candidates(self) -> list[tuple[str, str, str]]:
        """(name, sha, reason) for every branch --apply would delete."""
        out = [(d.name, d.tip, d.reason) for d in cb.removable(self.branches)]
        seen = {n for n, _, _ in out}
        for name, tip in sorted(self.freed.items()):
            if name not in seen:
                out.append((name, tip, "its worktree is removable and so is the branch"))
        return out

    def worktree_candidates(self) -> list[cw.Verdict]:
        return [v for v in self.worktrees if v.removable]


@dataclass
class Outcome:
    plan: Plan
    applied: bool = False
    backup: str | None = None
    removed_worktrees: list[str] = field(default_factory=list)
    kept_worktrees: list[tuple[str, str]] = field(default_factory=list)
    deleted_branches: list[tuple[str, str]] = field(default_factory=list)
    kept_branches: list[tuple[str, str]] = field(default_factory=list)


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


def repo_root(start: str | Path) -> str:
    done = _git(str(start), "rev-parse", "--show-toplevel")
    if done.returncode != 0:
        raise CleanError(f"not a git checkout: {start}")
    return done.stdout.strip()


def default_base(repo: str) -> str:
    """The remote base branch: origin/HEAD's target, else origin/main or origin/master."""
    done = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if done.returncode == 0 and done.stdout.strip():
        return done.stdout.strip()
    for ref in ("origin/main", "origin/master"):
        if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/{ref}").returncode == 0:
            return ref
    raise CleanError("cannot find the remote base branch (no origin/HEAD, origin/main or "
                     "origin/master); pass --base")


def configured_roots(settings: dict) -> list[object]:
    """`clean.scratchpad_roots` from gban's settings, nested or dotted. Validated later."""
    nested = settings.get("clean")
    value = nested.get("scratchpad_roots") if isinstance(nested, dict) else None
    if value is None:
        value = settings.get("clean.scratchpad_roots")
    if value is None:
        return []
    if not isinstance(value, list):
        raise cw.InvalidScratchpadRoot(value, "clean.scratchpad_roots must be a list of globs")
    return value


def live_child_worktrees(state_glob: str | None = None) -> list[str]:
    """Worktrees gbfleet's ledger names as live children, on this machine, for any repo.

    Reads `<tmp>/gbfleet-*/*.children.json`. A roster that cannot be read raises
    CleanError: the in-use check fails closed, so an unreadable ledger keeps every worktree.
    """
    pattern = state_glob or os.path.join(tempfile.gettempdir(), "gbfleet-*", "*.children.json")
    paths: list[str] = []
    for roster in sorted(glob.glob(pattern)):
        try:
            data = json.loads(Path(roster).read_text(encoding="utf-8"))
            rows = data["children"]
            if not isinstance(rows, list):
                raise ValueError("children is not a list")
            for row in rows:
                tree = row.get("worktree") if isinstance(row, dict) else None
                if not isinstance(tree, str) or not tree:
                    raise ValueError("a child has no worktree")
                paths.append(tree)
        except (OSError, ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise CleanError(f"gbfleet ledger {roster} unreadable: {exc}") from exc
    return paths


def build_plan(
    repo: str,
    *,
    base_ref: str | None = None,
    extra_roots: Iterable[object] = (),
    live_paths: Callable[[], list[str]] = live_child_worktrees,
    fetch=cb.fetch_pull_requests,
    now: float | None = None,
) -> Plan:
    """Read everything; change nothing. An invalid scratchpad root raises before any read."""
    roots = list(extra_roots)
    cw.validate_roots(roots)  # names the bad pattern; stops the command before removal
    base = base_ref or default_base(repo)
    if _git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode != 0:
        raise CleanError(f"base {base} is not a commit here")
    try:
        prs = fetch(repo)
        forge_failure = None
    except cb.ForgeError as exc:
        prs, forge_failure = {}, str(exc)
    decisions = cb.classify_branches(repo, base, prs, now, forge_failure=forge_failure)
    by_name = {d.name: d for d in decisions}

    def branch_removable(name: str) -> bool:
        # The branch rule with the checkout set aside: the worktree is what holds it.
        d = by_name.get(name)
        if d is None or d.local_only:
            return False
        action, _ = cb._decide(repo, base, name, d.tip, set(), prs.get(name, ()), forge_failure)
        return action == cb.REMOVABLE

    try:
        live = live_paths()
        ledger_failure = None
    except CleanError as exc:
        live, ledger_failure = [], str(exc)
    verdicts = cw.scan(repo, base_ref=base, extra_roots=roots, live_paths=live,
                       branch_removable=branch_removable)
    if ledger_failure is not None:
        verdicts = [cw.Verdict(v.path, False, f"cannot decide: {ledger_failure}")
                    if v.removable else v for v in verdicts]
    branch_of = {os.path.realpath(w.path): w.branch for w in cw.list_worktrees(repo)}
    freed: dict[str, str] = {}
    for v in verdicts:
        name = branch_of.get(os.path.realpath(v.path), "")
        if v.removable and name and name in by_name:
            freed[name] = by_name[name].tip
    return Plan(repo, base, decisions, verdicts, freed, forge_failure, ledger_failure)


def backup_dir_for(repo: str) -> Path:
    done = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if done.returncode != 0:
        raise BackupFailed(f"cannot find the git directory: {done.stderr.strip()}")
    return Path(done.stdout.strip()) / BACKUP_DIRNAME


_IS_WINDOWS = os.name == "nt"


def _fsync_directory(directory: Path) -> None:
    """Make the rename durable. POSIX only: Windows cannot open a directory
    as a file (EACCES), and NTFS journals the rename itself."""
    if _IS_WINDOWS:
        return
    dfd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def write_backup(plan: Plan, directory: Path, now: float | None = None) -> Path:
    """Write and fsync the backup of every candidate. Any failure is BackupFailed."""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() if now is None else now))
    lines = [
        f"# gban clean backup {stamp}Z, base {plan.base_ref}",
        f"# restore a branch: {RESTORE_HINT}",
        "# restore a worktree: restore its branch, then git worktree add <path> <branch>",
    ]
    branch_of = {os.path.realpath(w.path): (w.branch, w.head) for w in cw.list_worktrees(plan.repo)}
    for v in plan.worktree_candidates():
        branch, head = branch_of.get(os.path.realpath(v.path), ("", ""))
        lines.append(f"# worktree {v.path} {branch or 'detached ' + head}")
    lines += [f"{name}\t{sha}" for name, sha, _ in plan.branch_candidates()]
    body = "\n".join(lines) + "\n"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"backup-{stamp}-{os.getpid()}.txt"
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".backup-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        _fsync_directory(directory)
        if Path(path).read_text(encoding="utf-8") != body:
            raise OSError("backup read back differently from what was written")
    except OSError as exc:
        raise BackupFailed(f"backup not written, nothing removed: {exc}") from exc
    return path


def read_backup(path: str | Path) -> list[tuple[str, str]]:
    """(name, sha) for every branch line in a backup file."""
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, sha = line.split("\t", 1)
            out.append((name, sha))
    return out


def apply_plan(
    plan: Plan,
    *,
    backup_dir: Path | None = None,
    extra_roots: Iterable[object] = (),
    live_paths: Iterable[str] = (),
    now: float | None = None,
) -> Outcome:
    """Back up, then remove worktrees, then delete branches. Backup failure removes nothing."""
    out = Outcome(plan, applied=True)
    branches = plan.branch_candidates()
    worktrees = plan.worktree_candidates()
    if not branches and not worktrees:
        return out
    out.backup = str(write_backup(plan, backup_dir or backup_dir_for(plan.repo), now))

    candidates = set(plan.freed)
    for v in worktrees:
        done = cw.remove(plan.repo, v.path, base_ref=plan.base_ref, extra_roots=extra_roots,
                         live_paths=live_paths,
                         branch_removable=lambda n: n in candidates)
        if done.removable:
            out.removed_worktrees.append(v.path)
        else:
            out.kept_worktrees.append((v.path, done.reason))

    checked_out = cb.checked_out_branches(plan.repo)
    for name, sha, _ in branches:
        if name in checked_out:
            out.kept_branches.append((name, cb.R_CHECKED_OUT))
            continue
        done = _git(plan.repo, "update-ref", "-d", f"refs/heads/{name}", sha)
        if done.returncode != 0:
            out.kept_branches.append((name, f"not deleted: {done.stderr.strip() or 'moved since the scan'}"))
            continue
        _git(plan.repo, "config", "--remove-section", f"branch.{name}")  # absent is fine
        out.deleted_branches.append((name, sha))
    return out


def report(outcome: Outcome) -> dict:
    plan = outcome.plan
    kept = [d for d in plan.branches if d.action == cb.KEPT or d.local_only]
    data = {
        "base": plan.base_ref,
        "applied": outcome.applied,
        "forge_failure": plan.forge_failure,
        "ledger_failure": plan.ledger_failure,
        "candidates": {
            "worktrees": [{"path": v.path, "reason": v.reason} for v in plan.worktree_candidates()],
            "branches": [{"name": n, "sha": s, "reason": r} for n, s, r in plan.branch_candidates()],
        },
        "kept": {
            "worktrees": [{"path": v.path, "reason": v.reason} for v in plan.worktrees if not v.removable],
            "branches": [{"name": d.name, "reason": d.reason} for d in kept
                         if not d.local_only and d.name not in plan.freed],
            "local_only": [{"name": d.name, "age_days": d.age_days, "last_commit": d.last_commit}
                           for d in cb.local_only_listing(plan.branches)],
        },
    }
    data["totals"] = {
        "worktrees": len(data["candidates"]["worktrees"]),
        "branches": len(data["candidates"]["branches"]),
        "kept_worktrees": len(data["kept"]["worktrees"]),
        "kept_branches": len(data["kept"]["branches"]),
        "local_only": len(data["kept"]["local_only"]),
    }
    if outcome.applied:
        data["backup"] = outcome.backup
        data["restore"] = RESTORE_HINT
        data["removed"] = {
            "worktrees": outcome.removed_worktrees,
            "branches": [{"name": n, "sha": s} for n, s in outcome.deleted_branches],
        }
        data["not_removed"] = {
            "worktrees": [{"path": p, "reason": r} for p, r in outcome.kept_worktrees],
            "branches": [{"name": n, "reason": r} for n, r in outcome.kept_branches],
        }
    return data


def layout(data: dict, apply_command: str = "gban clean --apply") -> Output:
    """What `gban clean` prints: what was (or would be) removed first, what could not be read
    as problems, then every candidate and everything kept, each with its reason."""
    c, k, t = data["candidates"], data["kept"], data["totals"]
    applied = data["applied"]
    verb = "remove" if applied else "would remove"
    problems = []
    if data["forge_failure"]:
        problems.append(Problem(
            f"forge failure: {data['forge_failure']} — only branches merged by ancestry are "
            "removable; squash-merged branches are kept",
            "fix what it names (often a sign-in to the forge), then run clean again"))
    if data["ledger_failure"]:
        problems.append(Problem(
            f"gbfleet ledger failure: {data['ledger_failure']} — every worktree is kept",
            "fix what it names, then run clean again"))

    def group(title: str, entries: list[str]) -> list[Detail]:
        return [Detail(f"{title} ({len(entries)})"), *rows(f"  {e}" for e in entries)]

    details = [Detail("base", data["base"])]
    if applied:
        r, n = data["removed"], data["not_removed"]
        result = (f"gban clean: removed {len(r['worktrees'])} worktree(s) and "
                  f"{len(r['branches'])} branch(es)")
        held = [f"{w['path']} — {w['reason']}" for w in n["worktrees"]]
        held += [f"{b['name']} — {b['reason']}" for b in n["branches"]]
        if held:
            result += f"; {len(held)} candidate(s) not removed"
            details += group("candidates not removed", held)
        if data.get("backup"):
            details += [
                Detail("backup", data["backup"]),
                Detail("restore a branch with", f"{data['restore']} (a worktree: restore its "
                       "branch, then git worktree add <path> <branch>)")]
    else:
        result = (f"gban clean: dry run: nothing changed; would remove {t['worktrees']} "
                  f"worktree(s) and {t['branches']} branch(es)")
    details.append(Detail(
        "totals", f"{verb} {t['worktrees']} worktree(s) and {t['branches']} branch(es); "
        f"kept {t['kept_worktrees']} worktree(s), {t['kept_branches']} pushed branch(es), "
        f"{t['local_only']} local-only branch(es)"))
    details += group("worktrees to remove", [f"{w['path']} — {w['reason']}"
                                             for w in c["worktrees"]])
    details += group("branches to remove", [f"{b['name']} {b['sha'][:12]} — {b['reason']}"
                                            for b in c["branches"]])
    details += group("kept worktrees", [f"{w['path']} — {w['reason']}" for w in k["worktrees"]])
    details += group("kept branches with a pushed copy", [f"{b['name']} — {b['reason']}"
                                                          for b in k["branches"]])
    details += group("local-only branches, never removed — `git branch -D` is yours", [
        f"{b['name']} — {b['age_days']}d old, last commit: {b['last_commit']}"
        for b in k["local_only"]])
    step = [Step(apply_command, "remove the candidates")] if (
        not applied and (t["worktrees"] or t["branches"])) else []
    return Output(result=result, problems=problems, details=details, next=step)


def run(
    start: str | Path,
    *,
    apply: bool = False,
    base_ref: str | None = None,
    extra_roots: Iterable[object] = (),
    backup_dir: Path | None = None,
    live_paths: Callable[[], list[str]] = live_child_worktrees,
    fetch=cb.fetch_pull_requests,
    now: float | None = None,
) -> dict:
    repo = repo_root(start)
    roots = list(extra_roots)
    plan = build_plan(repo, base_ref=base_ref, extra_roots=roots, live_paths=live_paths,
                      fetch=fetch, now=now)
    if not apply:
        return report(Outcome(plan))
    if plan.ledger_failure is not None:
        live: list[str] = []  # every worktree was already kept in the plan
    else:
        live = live_paths()
    return report(apply_plan(plan, backup_dir=backup_dir, extra_roots=roots,
                             live_paths=live, now=now))
