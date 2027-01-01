"""Reading a contribution target with the watcher person's GitHub login (GRPH-3556, P170).

The target repository is read and written with the GitHub login of the person who runs the
watcher, on that machine. The Graphban server never holds that login: the watcher checks
whether `gh` on this host can read the target and reports only the outcome and the time it
checked. A refused login reports the target unreadable, never up to date.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

#: What `gh` says when it holds no usable credential. Lower case; matched as substrings.
_NO_AUTH_MARKS = (
    "gh auth login",
    "populate the gh_token",
    "not logged into any github host",
    "bad credentials",
    "http 401",
    "authentication",
)


@dataclass(frozen=True)
class TargetReading:
    """What a read of one target found. `detail` stays local; only the outcome and time go
    to the server."""

    readable: bool
    checked_at: str
    detail: str


def wall_now() -> datetime:
    """The clock a read's time is stamped from. Tests replace this; the watcher does not."""
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return wall_now().astimezone(timezone.utc).isoformat()


def _github_slug(address: str) -> str:
    """`owner/name` for a github.com address; empty for anything else."""
    from .mcp import normalize_remote

    parts = [part for part in normalize_remote(address or "").split("/") if part]
    if len(parts) == 3 and parts[0] == "github.com":
        return f"{parts[1]}/{parts[2]}"
    return ""


def local_origin(repo_path: Path | str) -> str:
    """The checkout's `origin` as `host/owner/name`, or "" when it has none."""
    from .mcp import normalize_remote

    try:
        done = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return normalize_remote((done.stdout or "").strip())


def read_target(target_repo: str, *, repo_path: Path | str = ".",
                timeout: float = 30.0) -> TargetReading:
    """Ask the local `gh` login whether the target repository can be read, and stamp when.

    `gh` inherits this machine's environment and stored login: no server-supplied token is
    used and the login is never returned. Any failure — refused login, no `gh`, timeout,
    rate limit — reads as unreadable, never as an up-to-date target.
    """
    from . import github_token

    checked = _stamp()
    slug = _github_slug(target_repo)
    if not slug:
        return TargetReading(False, checked, "target is not a github.com repository")
    refused = github_token.refused_gh(("api", f"repos/{slug}", "--jq", ".full_name"))
    if refused is not None:
        done = refused
    else:
        try:
            done = subprocess.run(
                ["gh", "api", f"repos/{slug}", "--jq", ".full_name"],
                cwd=str(repo_path), capture_output=True, text=True, timeout=timeout,
                env=github_token.env(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return TargetReading(False, checked, f"gh could not be run: {type(exc).__name__}")
    if done.returncode == 0:
        return TargetReading(True, checked, "read")
    said = f"{getattr(done, 'stderr', '') or ''}\n{getattr(done, 'stdout', '') or ''}".lower()
    if github_token.HOLDER_REFUSED in said:
        return TargetReading(False, checked, "GitHub holder refused")
    if any(mark in said for mark in _NO_AUTH_MARKS):
        return TargetReading(False, checked, "GitHub login refused")
    if "rate limit" in said:
        return TargetReading(False, checked, "GitHub rate limit")
    return TargetReading(False, checked, f"gh exited {done.returncode}")


# ---- Noticing the target branch (GRPH-3561, P170) -------------------------------------------
#
# The standing `--on target-moved` watcher fetches the target branch and compares it with the
# integration branch at most once every 30 minutes. What it found is kept on the watcher's
# machine with the time it looked. A failed fetch is a failed look with its time; it is never
# recorded as zero commits behind (an absence must not read as a clean result).

#: How often a target is fetched and compared. GitHub calls and the shared login make a
#: shorter interval wasteful; a person can still run the check on demand.
LOOK_EVERY_SECONDS = 1800

#: Private ref namespace the target branch is fetched into. No branch or tag of the checkout
#: is moved, and the remote configuration is not changed.
_TARGET_REF = "refs/gbfleet/target/{slug}/{branch}"

#: Private ref namespace the integration branch is fetched into from `origin`.
_INTEGRATION_REF = "refs/gbfleet/integration/{branch}"

#: Contribution methods whose target branch is tracked. `own` is never fetched, even when the
#: row keeps a target (the settings page keeps one on purpose).
TRACKED_METHODS = ("fork", "follow", "shared")


def tracks_target(setting: dict) -> bool:
    """Whether a contribution setting's method has a target branch to follow."""
    return str(setting.get("method") or "") in TRACKED_METHODS


@dataclass(frozen=True)
class TargetLook:
    """What one look at a target branch found, with the time it looked.

    `behind` and `conflict` are None when they could not be told (including a failed fetch):
    None is unknown, never zero and never a clean merge.
    """

    repo: str
    target_repo: str
    target_branch: str
    integration_branch: str
    looked_at: str
    failed: bool
    behind: int | None = None
    conflict: bool | None = None
    conflict_files: tuple[str, ...] = ()
    target_commit: str = ""
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "repo": self.repo,
            "target_repo": self.target_repo,
            "target_branch": self.target_branch,
            "integration_branch": self.integration_branch,
            "looked_at": self.looked_at,
            "failed": bool(self.failed),
            "behind": self.behind,
            "conflict": self.conflict,
            "conflict_files": list(self.conflict_files),
            "target_commit": self.target_commit,
            "detail": self.detail,
        }


def _target_url(target_repo: str) -> str:
    """The https address fetched for a github.com target; empty for another host."""
    slug = _github_slug(target_repo)
    return f"https://github.com/{slug}.git" if slug else ""


def _git(repo_path: Path | str, *args: str, timeout: float = 120.0,
         env: dict | None = None) -> subprocess.CompletedProcess[str]:
    # Git writes paths as UTF-8, including `merge-tree -z` and `ls-tree -z`. On Windows
    # `text=True` alone decodes that with the ANSI code page (cp1252), so `naïve.txt`
    # misses the sent record and the `named != path` check (GRPH-3561).
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
        timeout=timeout, env=env,
    )


def _commit(repo_path: Path | str, ref: str) -> str:
    """The commit `ref` names in this checkout, or "" when it does not resolve."""
    if not (ref or "").strip():
        return ""
    try:
        done = _git(repo_path, "rev-parse", "--verify", "--quiet",
                    f"{ref}^{{commit}}", timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""


def _fetch_into_repo(repo_path: Path | str, source: str, branch: str, ref: str,
                     timeout: float, what: str) -> tuple[bool, str]:
    """Fetch `branch` from `source` into `ref`; returns `(ok, detail)`."""
    from .worktree import git_env

    try:
        done = _git(
            repo_path, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
            source, f"+refs/heads/{branch}:{ref}", timeout=timeout,
            env=git_env(repo_path),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"fetch could not run: {type(exc).__name__}"
    if done.returncode != 0:
        said = "\n".join(part for part in (done.stderr, done.stdout) if part).strip()
        reason = said.replace("\n", " ")[:200] or f"git fetch exited {done.returncode}"
        return False, reason
    if not _commit(repo_path, ref):
        return False, f"the {what} ref did not arrive after fetch"
    return True, ""


def fetch_integration(repo_path: Path | str, branch: str, *,
                      timeout: float = 120.0) -> tuple[bool, str, str]:
    """Fetch the integration branch from `origin` into a private ref.

    Never falls back to the checkout's local branch: that branch is stale until someone pulls,
    which is exactly the answer noticing must not give. Returns `(ok, ref, detail)`.
    """
    branch = (branch or "").strip()
    if not branch:
        return False, "", "no integration branch to fetch"
    ref = _INTEGRATION_REF.format(branch=branch)
    ok, detail = _fetch_into_repo(repo_path, "origin", branch, ref, timeout,
                                  "integration")
    return ok, ref, detail


def fetch_target(repo_path: Path | str, target_repo: str, target_branch: str, *,
                 timeout: float = 120.0) -> tuple[bool, str, str]:
    """Fetch the target branch into this checkout's private ref namespace.

    Returns `(ok, ref, detail)`. The local GitHub login or credential helper talks to GitHub;
    the login never leaves this machine. A failed fetch is `ok=False` with its reason, never a
    silent zero.
    """
    slug = _github_slug(target_repo)
    branch = (target_branch or "").strip()
    if not slug:
        return False, "", "target is not a github.com repository"
    if not branch:
        return False, "", "no target branch to fetch"
    ref = _TARGET_REF.format(slug=slug, branch=branch)
    url = _target_url(target_repo)
    ok, detail = _fetch_into_repo(repo_path, url, branch, ref, timeout, "target")
    return ok, ref, detail


def _count_between(repo_path: Path | str, base: str, tip: str) -> int | None:
    """Commits `tip` has that `base` does not (how far `base` is behind `tip`), or None."""
    try:
        done = _git(repo_path, "rev-list", "--count", f"{base}..{tip}", timeout=30.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        return int((done.stdout or "").strip())
    except ValueError:
        return None


def look_at_target(repo_path: Path | str, *, repo: str, target_repo: str,
                   target_branch: str, integration_branch: str,
                   timeout: float = 120.0) -> TargetLook:
    """Fetch one target branch and record how far behind and whether a trial merge conflicts.

    The trial merge is `git merge-tree --write-tree`, which writes no worktree and moves no
    branch. Both branches are fetched (the integration branch from `origin`, the target from
    its repository). A failed fetch, an unreadable integration branch or a merge-tree that
    could not be asked leaves `behind` or `conflict` as None, with `failed=True` only for a
    failed look.
    """
    looked_at = _stamp()

    def unknown(detail: str) -> TargetLook:
        return TargetLook(
            repo=repo, target_repo=target_repo, target_branch=target_branch,
            integration_branch=integration_branch, looked_at=looked_at, failed=True,
            behind=None, conflict=None, detail=detail,
        )

    if not (integration_branch or "").strip():
        return unknown("no integration branch to compare against")
    ok, integration_ref, detail = fetch_integration(
        repo_path, integration_branch, timeout=timeout)
    if not ok:
        return unknown(f"integration fetch failed: {detail}")
    integration_sha = _commit(repo_path, integration_ref)
    if not integration_sha:
        return unknown(f"integration branch {integration_branch!r} could not be read after fetch")

    ok, ref, detail = fetch_target(repo_path, target_repo, target_branch, timeout=timeout)
    if not ok:
        return unknown(f"fetch failed: {detail}")
    target_commit = _commit(repo_path, ref)
    if not target_commit:
        return unknown("the fetched target commit cannot be read")

    behind = _count_between(repo_path, integration_sha, target_commit)
    if behind is None:
        return TargetLook(
            repo=repo, target_repo=target_repo, target_branch=target_branch,
            integration_branch=integration_branch, looked_at=looked_at, failed=True,
            behind=None, conflict=None, target_commit=target_commit,
            detail="could not count commits behind",
        )

    files = _conflicted_paths(repo_path, integration_sha, target_commit)
    if files is None:
        return TargetLook(
            repo=repo, target_repo=target_repo, target_branch=target_branch,
            integration_branch=integration_branch, looked_at=looked_at, failed=False,
            behind=behind, conflict=None, target_commit=target_commit,
            detail="trial merge could not be checked",
        )
    return TargetLook(
        repo=repo, target_repo=target_repo, target_branch=target_branch,
        integration_branch=integration_branch, looked_at=looked_at, failed=False,
        behind=behind, conflict=bool(files), conflict_files=tuple(files),
        target_commit=target_commit, detail="",
    )


def _conflicted_paths(repo_path: Path | str, ref: str, other: str) -> list[str] | None:
    """The files `merge-tree` reports conflicted, read NUL-separated so non-ASCII names
    are exact rather than git-quoted. None when the merge could not be asked."""
    from .worktree import branch_rev

    other_ref = branch_rev(repo_path, other)
    if not _commit(repo_path, ref) or not _commit(repo_path, other_ref):
        return None
    try:
        done = _git(repo_path, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                    "-z", ref, other_ref, timeout=120.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return []
    if done.returncode != 1:
        return None
    # The first NUL-separated field is the tree id; conflicted paths follow it raw.
    parts = (done.stdout or "").split("\0")
    return sorted({path for path in parts[1:] if path})


def describe_look(look: TargetLook) -> str:
    """One line for a watcher log: a failed look names its time and never says zero behind."""
    where = f"{look.target_repo} {look.target_branch}"
    if look.failed:
        return f"failed look at {look.looked_at} for {where}: {look.detail}"
    if look.behind is None:
        return f"look at {look.looked_at} for {where}: commits behind unknown"
    if look.conflict is None:
        merge = "trial merge unknown"
    elif look.conflict:
        merge = f"trial merge conflicts in {len(look.conflict_files)} file(s)"
    else:
        merge = "trial merge clean"
    return f"look at {look.looked_at} for {where}: {look.behind} commits behind, {merge}"


def _record_key(repo: str, target_repo: str, target_branch: str) -> str:
    import hashlib

    raw = f"{repo}\n{target_repo}\n{target_branch}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def record_path(directory: Path | str, repo: str, target_repo: str,
                target_branch: str) -> Path:
    """Where one target's last look is kept on the watcher's machine."""
    return Path(directory) / f"target-look-{_record_key(repo, target_repo, target_branch)}.json"


def save_look(directory: Path | str, look: TargetLook, *,
              key_branch: str | None = None) -> Path:
    """Store one look beside the watcher's state, atomically enough for a restart.

    `key_branch` is the setting's configured branch when the look came from a target with no
    branch set and its default branch was resolved: the throttle then finds the record before
    asking GitHub again.
    """
    import json

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    branch = look.target_branch if key_branch is None else key_branch
    path = record_path(directory, look.repo, look.target_repo, branch)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(look.as_dict(), indent=2, sort_keys=True))
    tmp.replace(path)
    return path


def load_look(directory: Path | str, repo: str, target_repo: str,
              target_branch: str) -> dict | None:
    """The last look stored for one target, or None when none was recorded."""
    import json

    path = record_path(directory, repo, target_repo, target_branch)
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def look_due(last_looked_at: str | None, *, now: datetime | None = None,
             every_seconds: int = LOOK_EVERY_SECONDS) -> bool:
    """Whether a target whose last look was `last_looked_at` may be fetched now."""
    if not last_looked_at:
        return True
    try:
        previous = datetime.fromisoformat(str(last_looked_at).replace("Z", "+00:00"))
    except ValueError:
        return True
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    current = now or wall_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current - previous).total_seconds() >= every_seconds


def _target_default_branch(target_repo: str, repo_path: Path | str) -> str:
    """The target repository's default branch from GitHub, or "" when it cannot be read."""
    from . import github_token

    slug = _github_slug(target_repo)
    if not slug:
        return ""
    refused = github_token.refused_gh(("api", f"repos/{slug}", "--jq", ".default_branch"))
    if refused is not None:
        done = refused
    else:
        try:
            done = subprocess.run(
                ["gh", "api", f"repos/{slug}", "--jq", ".default_branch"],
                cwd=str(repo_path), capture_output=True, text=True, timeout=30.0,
                env=github_token.env(),
            )
        except (OSError, subprocess.SubprocessError):
            return ""
    if done.returncode != 0:
        return ""
    return (done.stdout or "").strip()


def integration_branch_for(client, repo_path: Path | str) -> str:
    """The integration branch: the project's measured gitops base, else origin's default."""
    from . import supervisor
    from .worktree import default_ref

    branch, _note = supervisor.gitops_base_branch(client)
    if branch:
        return branch
    ref = default_ref(repo_path, "origin")
    if ref.startswith("origin/"):
        return ref.split("/", 1)[1]
    return ""


def notice_targets(client, *, repo: Path | str, directory: Path | str,
                   project_id: str = "", log=print,
                   now: datetime | None = None) -> list[TargetLook]:
    """One `--on target-moved` noticing pass over the checkout's contribution settings.

    Each tracked target is fetched at most once every `LOOK_EVERY_SECONDS`. The record keeps
    when it looked, commits behind and whether a trial merge conflicts; a failed fetch is
    recorded as a failed look with its time and unknown (None) behind, never zero. Returns
    the looks actually taken in this pass.
    """
    origin = local_origin(repo)
    if not origin:
        log(f"watcher: no origin under {repo}; no contribution target to notice")
        return []
    from .client import ObservationRefused

    project = project_id or client.project_id
    if not project:
        project = client.get_spend_limits().get("project_id")
        if not project:
            raise ObservationRefused("spend limits did not name the watcher's project")
    got = client.get_contributions(project, repo=origin)
    rows = got.get("contributions") or []
    if not rows:
        return []
    current = now or wall_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    integration = ""
    looks: list[TargetLook] = []
    for setting in rows:
        if not tracks_target(setting):
            continue
        target = setting.get("target_repo")
        if not target:
            continue
        configured_branch = str(setting.get("target_branch") or "").strip()
        # The throttle is checked before anything asks GitHub for the default branch, so a
        # target with no branch set costs one default-branch read per 30 minutes, not per cycle.
        previous = load_look(directory, origin, str(target), configured_branch)
        if previous is not None and not look_due(
                str(previous.get("looked_at") or ""), now=current):
            continue
        branch = configured_branch
        if not branch:
            branch = _target_default_branch(str(target), repo)
        if not branch:
            look = TargetLook(
                repo=origin, target_repo=str(target), target_branch="",
                integration_branch="", looked_at=current.isoformat(), failed=True,
                detail="no target branch to fetch",
            )
            save_look(directory, look, key_branch=configured_branch)
            log(f"watcher: {describe_look(look)}")
            looks.append(look)
            continue
        if not integration:
            integration = integration_branch_for(client, repo)
        look = look_at_target(
            repo, repo=origin, target_repo=str(target), target_branch=branch,
            integration_branch=integration,
        )
        save_look(directory, look, key_branch=configured_branch)
        log(f"watcher: {describe_look(look)}")
        looks.append(look)
    return looks


# ---- After the target squashed our work (GRPH-3561, P170) -----------------------------------

@dataclass(frozen=True)
class ConflictResolution:
    """What a trial merge of the target into our branch found, and how it was resolved.

    `kept` are conflicted files whose target version is exactly the version we sent: our
    version is kept because it already includes theirs. `ticket` are every other conflicted
    file; they need a maintenance ticket. `tree` is the resulting merge tree when no file
    needs a ticket, and empty otherwise or when the check could not be asked.
    """

    checked: bool = True
    conflicts: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    ticket: tuple[str, ...] = ()
    tree: str = ""

    @property
    def clean(self) -> bool:
        return self.checked and not self.ticket


def _blob_at(repo_path: Path | str, ref: str, path: str) -> str:
    try:
        done = _git(repo_path, "rev-parse", "--verify", "--quiet", f"{ref}:{path}",
                    timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""


def _file_versions(repo_path: Path | str, ref: str, path: str) -> set[str]:
    """The git blob id of one file at `ref`; only the id, never its bytes (a file can be
    binary, and decoding it as text raises UnicodeDecodeError)."""
    blob = _blob_at(repo_path, ref, path)
    return {blob} if blob else set()


def _sent_matches(repo_path: Path | str, target_ref: str, path: str,
                  sent_version: str | None) -> bool:
    """Whether the target's version of `path` is exactly the version we sent."""
    raw = str(sent_version or "").strip()
    if not raw:
        return False
    candidates = {raw, raw.removeprefix("sha256:"), raw.removeprefix("sha1:")}
    return bool(candidates & _file_versions(repo_path, target_ref, path))


def _merge_tree(repo_path: Path | str, ours_ref: str, target_ref: str) -> tuple[int, str]:
    """Run merge-tree; returns (returncode, tree-sha-or-empty)."""
    try:
        done = _git(repo_path, "merge-tree", "--write-tree", "--no-messages",
                    ours_ref, target_ref, timeout=120.0)
    except (OSError, subprocess.SubprocessError):
        return 2, ""
    tree = ((done.stdout or "").splitlines() or [""])[0].strip()
    return done.returncode, tree


def _tree_keeping_ours(repo_path: Path | str, tree: str, ours_ref: str,
                       kept: list[str]) -> str:
    """Replace each kept conflicted path in `tree` with our branch's version.

    Keeps our later changes as well as the version we sent: the target already has the sent
    version, so our version is the one that includes both sides. A path we deleted is
    removed from the tree.
    """
    import os
    import tempfile

    fetch = tempfile.NamedTemporaryFile(prefix="gbfleet-merge-index-", delete=False)
    fetch.close()
    env = {**os.environ, "GIT_INDEX_FILE": fetch.name}
    try:
        read = _git(repo_path, "read-tree", tree, env=env)
        if read.returncode != 0:
            return ""
        for path in kept:
            # `-z` keeps non-ASCII paths raw instead of git's quoted form.
            listed = _git(repo_path, "ls-tree", "-z", ours_ref, "--", path)
            if listed.returncode != 0:
                # A failed read is not "we deleted it": return no tree.
                return ""
            entries = [entry for entry in (listed.stdout or "").split("\0") if entry]
            if not entries:
                # Our branch deleted it; keeping our version removes it from the merge tree.
                removed = _git(repo_path, "update-index", "--force-remove", "--", path, env=env)
                if removed.returncode != 0:
                    return ""
                continue
            line = entries[0]
            meta, sep, named = line.partition("\t")
            parts = meta.split()
            if not sep or len(parts) != 3 or named != path:
                return ""
            mode, _kind, blob = parts
            added = _git(repo_path, "update-index", "--add", "--cacheinfo", mode, blob, path,
                         env=env)
            if added.returncode != 0:
                return ""
        written = _git(repo_path, "write-tree", env=env)
        return (written.stdout or "").strip() if written.returncode == 0 else ""
    finally:
        try:
            os.unlink(fetch.name)
        except OSError:
            pass


def resolve_squash_conflicts(repo_path: Path | str, target_ref: str, ours_ref: str,
                             sent: dict[str, str] | None = None) -> ConflictResolution:
    """Resolve a target merge after the target squash-merged our work (GRPH-3561).

    `conflicts` is read with the same trial merge the noticing pass uses. For each conflicted
    file: when the target's version is exactly the version we sent (`sent[path]`), our
    version is kept and no ticket is needed; otherwise the file is named in `ticket`. When
    every conflict is kept (or the merge is clean) `tree` is the resulting merge tree, ready
    for a real two-parent merge commit.
    """
    sent = sent or {}
    files = _conflicted_paths(repo_path, ours_ref, target_ref)
    if files is None:
        return ConflictResolution(checked=False)
    conflicts = tuple(files)
    kept: list[str] = []
    ticket: list[str] = []
    for path in conflicts:
        if _sent_matches(repo_path, target_ref, path, sent.get(path)):
            kept.append(path)
        else:
            ticket.append(path)
    if ticket:
        return ConflictResolution(
            checked=True, conflicts=conflicts, kept=tuple(kept), ticket=tuple(ticket))
    code, tree = _merge_tree(repo_path, ours_ref, target_ref)
    if code not in (0, 1) or not tree:
        return ConflictResolution(
            checked=False, conflicts=conflicts, kept=tuple(kept), ticket=())
    if conflicts:
        tree = _tree_keeping_ours(repo_path, tree, ours_ref, kept)
        if not tree:
            return ConflictResolution(
                checked=False, conflicts=conflicts, kept=tuple(kept), ticket=())
    return ConflictResolution(
        checked=True, conflicts=conflicts, kept=tuple(kept), ticket=(), tree=tree)


def commit_merge(repo_path: Path | str, tree: str, ours_ref: str, target_ref: str,
                 message: str) -> str:
    """Write a real merge commit over `tree` with two parents (ours then target)."""
    ours = _commit(repo_path, ours_ref)
    target = _commit(repo_path, target_ref)
    if not tree or not ours or not target:
        return ""
    try:
        done = _git(repo_path, "commit-tree", tree, "-p", ours, "-p", target,
                    "-m", message, timeout=30.0)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""
