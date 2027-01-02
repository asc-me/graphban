"""Reading a contribution target with the watcher person's GitHub login (GRPH-3556, P170).

The target repository is read and written with the GitHub login of the person who runs the
watcher, on that machine. The Graphban server never holds that login: the watcher checks
whether `gh` on this host can read the target and reports only the outcome and the time it
checked. A refused login reports the target unreadable, never up to date.
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import hostos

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
    default_branch: str = ""
    metadata: dict | None = None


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
                timeout: float = 30.0, resolve_branch: bool = False,
                include_metadata: bool = False) -> TargetReading:
    """Ask the local `gh` login whether the target repository can be read, and stamp when.

    `gh` inherits this machine's environment and stored login: no server-supplied token is
    used and the login is never returned. Any failure — refused login, no `gh`, timeout,
    rate limit — reads as unreadable, never as an up-to-date target. When a branch is
    needed, the same repository request supplies its default branch.
    """
    from . import github_token

    checked = _stamp()
    slug = _github_slug(target_repo)
    if not slug:
        return TargetReading(False, checked, "target is not a github.com repository")
    query = ".default_branch // empty" if resolve_branch else ".full_name"
    args = ("api", f"repos/{slug}") if include_metadata else ("api", f"repos/{slug}", "--jq", query)
    refused = github_token.refused_gh(args)
    if refused is not None:
        done = refused
    else:
        try:
            done = subprocess.run(
                ["gh", *args],
                cwd=str(repo_path), capture_output=True, text=True, timeout=timeout,
                env=github_token.env(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return TargetReading(False, checked, f"gh could not be run: {type(exc).__name__}")
    if done.returncode == 0:
        if include_metadata:
            metadata = _repository_metadata(done.stdout) or {}
            branch = str(metadata.get("default_branch") or "")
            return TargetReading(True, checked, "read", default_branch=branch, metadata=metadata)
        branch = (done.stdout or "").strip() if resolve_branch else ""
        return TargetReading(True, checked, "read", default_branch=branch)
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

#: Short fixed phrases a failed look may report to the server (GRPH-3720). Git's own output
#: stays on this machine, so the wire carries one of these and never `detail`.
LOOK_FAIL_NO_INTEGRATION = "no integration branch"
LOOK_FAIL_INTEGRATION_FETCH = "integration fetch failed"
LOOK_FAIL_INTEGRATION_UNREADABLE = "integration branch unreadable"
LOOK_FAIL_TARGET_FETCH = "target fetch failed"
LOOK_FAIL_TARGET_COMMIT = "target commit unreadable"
LOOK_FAIL_COMMIT_COUNT = "commit count failed"
LOOK_FAIL_NO_TARGET_BRANCH = "no target branch"
LOOK_FAIL_GENERIC = "look failed"
LOOK_FAIL_REASONS = (
    LOOK_FAIL_NO_INTEGRATION,
    LOOK_FAIL_INTEGRATION_FETCH,
    LOOK_FAIL_INTEGRATION_UNREADABLE,
    LOOK_FAIL_TARGET_FETCH,
    LOOK_FAIL_TARGET_COMMIT,
    LOOK_FAIL_COMMIT_COUNT,
    LOOK_FAIL_NO_TARGET_BRANCH,
    LOOK_FAIL_GENERIC,
)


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
    reason: str = ""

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
            "reason": self.reason,
        }


def look_report_payload(look: TargetLook) -> dict:
    """The safe wire shape of one look for `POST .../contributions/look-report`.

    Carries only the fixed fields the server stores: when it looked, whether it failed,
    commits behind, whether a trial merge conflicts and how many files, the target commit
    and a short fixed failure phrase. `detail`, `conflict_files` paths, Git output, file
    contents and the GitHub login stay on this machine.
    """
    conflict = look.conflict
    if conflict is True:
        count = len(look.conflict_files)
    elif conflict is False:
        count = 0
    else:
        count = None
    return {
        "repo": look.repo,
        "target_repo": look.target_repo,
        "target_branch": look.target_branch,
        "looked_at": look.looked_at,
        "failed": bool(look.failed),
        "behind": None if look.failed else look.behind,
        "conflict": None if look.failed else conflict,
        "conflict_count": None if look.failed else count,
        "target_commit": look.target_commit,
        "reason": (look.reason or LOOK_FAIL_GENERIC) if look.failed else "",
    }


def _target_url(target_repo: str) -> str:
    """The https address fetched for a github.com target; empty for another host."""
    slug = _github_slug(target_repo)
    return f"https://github.com/{slug}.git" if slug else ""


def _git(repo_path: Path | str, *args: str, timeout: float = 120.0,
         env: dict | None = None) -> subprocess.CompletedProcess[str]:
    # Decode Git's UTF-8 independently of the Windows code page. Subprocess text mode
    # also turns CR and CRLF into LF, collapsing distinct paths in NUL-delimited output.
    result = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True, timeout=timeout, env=env,
    )
    return subprocess.CompletedProcess(
        result.args, result.returncode,
        result.stdout.decode("utf-8", errors="surrogateescape"),
        result.stderr.decode("utf-8", errors="surrogateescape"),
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

    def unknown(detail: str, reason: str) -> TargetLook:
        return TargetLook(
            repo=repo, target_repo=target_repo, target_branch=target_branch,
            integration_branch=integration_branch, looked_at=looked_at, failed=True,
            behind=None, conflict=None, detail=detail, reason=reason,
        )

    if not (integration_branch or "").strip():
        return unknown("no integration branch to compare against", LOOK_FAIL_NO_INTEGRATION)
    ok, integration_ref, detail = fetch_integration(
        repo_path, integration_branch, timeout=timeout)
    if not ok:
        return unknown(f"integration fetch failed: {detail}", LOOK_FAIL_INTEGRATION_FETCH)
    integration_sha = _commit(repo_path, integration_ref)
    if not integration_sha:
        return unknown(
            f"integration branch {integration_branch!r} could not be read after fetch",
            LOOK_FAIL_INTEGRATION_UNREADABLE,
        )

    ok, ref, detail = fetch_target(repo_path, target_repo, target_branch, timeout=timeout)
    if not ok:
        return unknown(f"fetch failed: {detail}", LOOK_FAIL_TARGET_FETCH)
    target_commit = _commit(repo_path, ref)
    if not target_commit:
        return unknown("the fetched target commit cannot be read", LOOK_FAIL_TARGET_COMMIT)

    behind = _count_between(repo_path, integration_sha, target_commit)
    if behind is None:
        return TargetLook(
            repo=repo, target_repo=target_repo, target_branch=target_branch,
            integration_branch=integration_branch, looked_at=looked_at, failed=True,
            behind=None, conflict=None, target_commit=target_commit,
            detail="could not count commits behind", reason=LOOK_FAIL_COMMIT_COUNT,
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


# ---- What a read says about opening a PR and the target's branches (GRPH-3717, P170) --------
#
# The same local `gh` login reads the target's repository metadata and merged-PR search. It
# never writes to the target and never opens a PR to find out. What cannot be told from a
# read is None, never a guess; an archived (or disabled, or PR-disabled) repository is False.
# Branch counts use the same rule as `gban setup`: one paged GraphQL search of PRs merged in
# the last 30 days, counted by base branch, busiest first, at most 20.

#: How often branch counts are refreshed per target (GRPH-3717). The login is shared with
#: every drain on the machine, so one target is counted at most once in this window no
#: matter which source or which watcher asks. Branch counting has its own slower pace
#: than the read check.
BRANCH_COUNTS_REFRESH_SECONDS = 6 * 3600
MERGE_WINDOW_DAYS = 30
LISTED_BRANCHES = 20
SEARCH_PAGE = 100
SEARCH_CAP = 1000
_MERGED_SEARCH = """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: PAGE, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { baseRef { name } } }
  }
}
""".strip().replace("PAGE", str(SEARCH_PAGE))


def _gh(repo_path: Path | str, *args: str, timeout: float = 30.0):
    """Run one `gh` call with this machine's login; None when it could not run."""
    from . import github_token

    refused = github_token.refused_gh(args)
    if refused is not None:
        return refused
    try:
        return subprocess.run(
            ["gh", *args], cwd=str(repo_path), capture_output=True, text=True,
            timeout=timeout, env=github_token.env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def read_repository(target_repo: str, *, repo_path: Path | str = ".",
                    timeout: float = 30.0) -> dict | None:
    """The target repository object GitHub returns to the local login, or None."""
    slug = _github_slug(target_repo)
    if not slug:
        return None
    done = _gh(repo_path, "api", f"repos/{slug}", timeout=timeout)
    if done is None or done.returncode != 0:
        return None
    return _repository_metadata(done.stdout)


def _repository_metadata(stdout: str) -> dict | None:
    import json

    try:
        data = json.loads(stdout or "{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def can_open_pr(target_repo: str, *, repo_path: Path | str = ".",
                metadata: dict | None = None, timeout: float = 30.0) -> bool | None:
    """Whether the local login can open a PR on the target, from GitHub's repository read.

    A blocked repository is False: archived, disabled, or PRs disabled. GitHub's
    `pull_request_creation_policy` says who may create PRs: `all` is True (the
    target was read, so the login has access), `collaborators_only` is True when the
    permissions read says this login is a collaborator with write (push/maintain/admin),
    and None when a read cannot tell whether it is a collaborator. With the policy absent,
    a write permission is True and everything else is None. A failed or unreadable answer
    is None, never a guess; the login and reply text stay local.
    """
    data = metadata if metadata is not None else read_repository(
        target_repo, repo_path=repo_path, timeout=timeout)
    if not isinstance(data, dict):
        return None
    if data.get("archived") is True:
        return False
    if data.get("disabled") is True:
        return False
    if data.get("has_pull_requests") is False:
        return False
    permissions = data.get("permissions")
    permissions = permissions if isinstance(permissions, dict) else None
    if permissions is not None and permissions.get("pull") is False:
        return False
    write = bool(permissions and any(
        permissions.get(key) is True for key in ("push", "maintain", "admin")))
    policy = str(data.get("pull_request_creation_policy") or "").strip().lower()
    if policy == "all":
        return True
    if policy == "collaborators_only":
        return True if write else None
    if policy:
        return None
    return True if write else None


def _graphql(repo_path: Path | str, query: str, variables: dict,
             timeout: float = 30.0) -> dict | None:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is None:
            continue
        args += ["-f", f"{key}={value}"]
    done = _gh(repo_path, *args, timeout=timeout)
    if done is None or done.returncode != 0:
        return None
    try:
        import json

        body = json.loads((done.stdout or "").strip() or "{}")
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("errors"):
        return None
    data = body.get("data")
    return data if isinstance(data, dict) else None


def read_branch_merge_counts(target_repo: str, *, repo_path: Path | str = ".",
                             default_branch: str = "", days: int = MERGE_WINDOW_DAYS,
                             now: datetime | None = None, limit: int = LISTED_BRANCHES,
                             timeout: float = 30.0) -> list[dict] | None:
    """Target branches with merged-PR counts in the last `days` days, busiest first.

    Same rule as `gban setup` (GRPH-3558): one paged GraphQL search of merged PRs ordered by
    update time, counted by `baseRef.name`, stopping at GitHub's 1,000-result cap. Includes
    the target's default branch even at zero and sorts ties with the default branch first,
    then by name, capped at `limit` (20). None on any failed read — a failed lookup is never
    reported as zero merges. The login and GitHub's reply text stay on this machine.
    """
    slug = _github_slug(target_repo)
    if not slug or limit < 1:
        return None
    if not default_branch:
        done = _gh(repo_path, "api", f"repos/{slug}", "--jq", ".default_branch",
                   timeout=timeout)
        if done is None or done.returncode != 0:
            return None
        default_branch = (done.stdout or "").strip()
        if not default_branch:
            return None
    at = now or wall_now()
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    since = (at.astimezone(timezone.utc) - timedelta(days=days)).date().isoformat()
    query = f"repo:{slug} is:pr is:merged merged:>={since} sort:updated-desc"
    by_base: dict[str, int] = {}
    cursor = None
    scanned = 0
    while scanned < SEARCH_CAP:
        data = _graphql(repo_path, _MERGED_SEARCH, {"q": query, "cursor": cursor},
                        timeout=timeout)
        if data is None:
            return None
        search = data.get("search")
        if not isinstance(search, dict):
            return None
        nodes = search.get("nodes")
        if not isinstance(nodes, list):
            return None
        if not nodes:
            break
        for node in nodes:
            if scanned >= SEARCH_CAP:
                break
            scanned += 1
            ref = node.get("baseRef") if isinstance(node, dict) else None
            if not isinstance(ref, dict):
                continue
            name = str(ref.get("name") or "").strip()
            if name:
                by_base[name] = by_base.get(name, 0) + 1
        page = search.get("pageInfo") if isinstance(search.get("pageInfo"), dict) else {}
        if scanned >= SEARCH_CAP or not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
        if not cursor:
            break
    if default_branch:
        by_base.setdefault(default_branch, 0)
    rows = [
        {"name": name, "merged_count": count}
        for name, count in by_base.items() if name
    ]
    rows.sort(key=lambda row: (-row["merged_count"],
                               row["name"] != default_branch, row["name"]))
    return rows[:limit]


def _target_identity(target_repo: str) -> str:
    """`owner/name` for one GitHub target, so its spellings share one cache entry."""
    slug = _github_slug(target_repo)
    if slug:
        return slug
    parts = [part for part in (target_repo or "").strip().lower().split("/") if part]
    if len(parts) == 2:
        return f"{parts[0]}/{parts[1]}"
    if len(parts) >= 3 and parts[0] == "github.com":
        return f"{parts[1]}/{parts[2]}"
    return (target_repo or "").strip().lower()


def _target_cache_key(target_repo: str) -> str:
    """The cache name for one target. The source repository is not part of it."""
    import hashlib

    return hashlib.sha256(_target_identity(target_repo).encode("utf-8")).hexdigest()[:24]


def branch_counts_cache_dir() -> Path:
    """The one directory every watcher on this machine caches target branch counts in.

    A watcher state directory (`watchers/<event>`) would let each watcher refresh the
    same target. The GitHub login is shared, so the file lives beside those directories,
    not inside one of them.
    """
    from .service import CONFIG_DIR

    return CONFIG_DIR / "target-branches"


def branch_counts_cache_path(directory: Path | str, target_repo: str) -> Path:
    """Where one target's branch counts and refresh time are kept on this machine."""
    return Path(directory) / f"target-branches-{_target_cache_key(target_repo)}.json"


def load_branch_counts_cache(directory: Path | str, target_repo: str) -> dict | None:
    import json

    path = branch_counts_cache_path(directory, target_repo)
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def look_due(last_looked_at: str | None, *, now: datetime | None = None,
             every_seconds: int = LOOK_EVERY_SECONDS) -> bool:
    """Whether a target whose last look was `last_looked_at` may be fetched now."""
    return _refresh_due(last_looked_at, now, every_seconds)


def branch_counts_due(fetched_at: str | None, *, now: datetime | None = None,
                      every_seconds: int = BRANCH_COUNTS_REFRESH_SECONDS) -> bool:
    """Whether branch counts last refreshed at `fetched_at` may be refreshed now."""
    return _refresh_due(fetched_at, now, every_seconds)


def _refresh_due(fetched_at: str | None, now: datetime | None, every_seconds: int) -> bool:
    if not fetched_at:
        return True
    try:
        previous = datetime.fromisoformat(str(fetched_at).replace("Z", "+00:00"))
    except ValueError:
        return True
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    current = now or wall_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current - previous).total_seconds() >= every_seconds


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
                   on_read: Callable[[str, dict, TargetReading], None] | None = None,
                   on_look: Callable[[str, dict, TargetLook], None] | None = None,
                   now: datetime | None = None) -> list[TargetLook]:
    """One `--on target-moved` noticing pass over the checkout's contribution settings.

    Each tracked target is fetched at most once every `LOOK_EVERY_SECONDS`. The record keeps
    when it looked, commits behind and whether a trial merge conflicts; a failed fetch is
    recorded as a failed look with its time and unknown (None) behind, never zero. Returns
    the looks actually taken in this pass. The watcher reports readability through
    `on_read` only when a look is due, using the same read that resolves a missing branch;
    each look, successful or failed, is handed to `on_look` so it can be sent to the server.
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
        # Check the configured key before any GitHub read, including a failed lookup.
        previous = load_look(directory, origin, str(target), configured_branch)
        if previous is not None and not look_due(
                str(previous.get("looked_at") or ""), now=current):
            continue
        branch = configured_branch
        if on_read is not None or not branch:
            reading = read_target(target, repo_path=repo, resolve_branch=not branch,
                                  include_metadata=on_read is not None)
            if on_read is not None:
                on_read(project, setting, reading)
            branch = branch or reading.default_branch
        if not branch:
            look = TargetLook(
                repo=origin, target_repo=str(target), target_branch="",
                integration_branch="", looked_at=current.isoformat(), failed=True,
                detail="no target branch to fetch", reason=LOOK_FAIL_NO_TARGET_BRANCH,
            )
            save_look(directory, look, key_branch=configured_branch)
            log(f"watcher: {describe_look(look)}")
            looks.append(look)
            if on_look is not None:
                on_look(project, setting, look)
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
        if on_look is not None:
            on_look(project, setting, look)
        if not look.failed and str(look.target_commit or "").strip():
            try:
                outcome = clean_update(client, repo=repo, directory=directory,
                                       setting=setting, look=look, log=log)
                if outcome.status in (UPDATE_NEEDS_WORK, UPDATE_FAILED):
                    log(f"watcher: update for {look.target_repo} {look.target_branch}: "
                        f"{outcome.status}: {outcome.reason}")
            except Exception as exc:  # noqa: BLE001 — an update fault never stops noticing
                log(f"watcher: its target update did not run ({exc})")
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
    sent_error: str = ""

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
                  sent_version: str | list[str] | tuple[str, ...] | None) -> bool:
    """Whether the target's version of `path` is any version we sent for it.

    A plain string is accepted for callers with one recorded version; a list carries every
    version sent over time, so an older squashed version still matches after a newer send.
    """
    if sent_version is None:
        return False
    values = ([sent_version] if isinstance(sent_version, str)
              else list(sent_version) if isinstance(sent_version, (list, tuple, set))
              else [sent_version])
    candidates: set[str] = set()
    for value in values:
        raw = str(value or "").strip()
        if not raw:
            continue
        candidates.update({raw, raw.removeprefix("sha256:"), raw.removeprefix("sha1:")})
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


def resolve_squash_conflicts(
    repo_path: Path | str, target_ref: str, ours_ref: str,
    sent: dict[str, str | list[str]] | None = None,
    *,
    sent_loader: Callable[[], dict] | None = None,
) -> ConflictResolution:
    """Resolve a target merge after the target squash-merged our work (GRPH-3561).

    `conflicts` is read with the same trial merge the noticing pass uses. For each conflicted
    file: when the target's version is exactly the version we sent (`sent[path]`), our
    version is kept and no ticket is needed; otherwise the file is named in `ticket`. When
    every conflict is kept (or the merge is clean) `tree` is the resulting merge tree, ready
    for a real two-parent merge commit. `sent_loader` is asked for the sent versions only
    when the trial merge actually conflicts; a failed read leaves `checked` false with
    `sent_error`, so no ticket is filed for files that may have been sent.
    """
    files = _conflicted_paths(repo_path, ours_ref, target_ref)
    if files is None:
        return ConflictResolution(checked=False)
    conflicts = tuple(files)
    if conflicts and sent is None and sent_loader is not None:
        try:
            sent = sent_loader() or {}
        except Exception as exc:  # noqa: BLE001 — unread is not empty
            return ConflictResolution(
                checked=False, conflicts=conflicts,
                sent_error=f"sent file versions could not be read: {type(exc).__name__}",
            )
    sent = sent or {}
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


def _resolve_integration_conflicts(
        repo_path: Path | str, *, head: str, integration_head: str, target_ref: str,
        sent: dict[str, str | list[str]] | None = None,
        sent_loader: Callable[[], dict] | None = None) -> ConflictResolution:
    """Conflicts between an open update PR's head and our current integration branch.

    Files whose target version is one we sent are `kept`: our branch's version wins there.
    The sent record is read only when there is an actual conflict; a failed read leaves
    `checked` false with `sent_error`, so nothing is filed from an unread record.
    """
    files = _conflicted_paths(repo_path, head, integration_head)
    if files is None:
        return ConflictResolution(checked=False)
    conflicts = tuple(files)
    if not conflicts:
        return ConflictResolution(checked=True)
    if sent is None and sent_loader is not None:
        try:
            sent = sent_loader() or {}
        except Exception as exc:  # noqa: BLE001 — unread is not empty
            return ConflictResolution(
                checked=False, conflicts=conflicts,
                sent_error=f"sent file versions could not be read: {type(exc).__name__}",
            )
    sent = sent or {}
    kept: list[str] = []
    ticket: list[str] = []
    for path in conflicts:
        if _sent_matches(repo_path, target_ref, path, sent.get(path)):
            kept.append(path)
        else:
            ticket.append(path)
    return ConflictResolution(
        checked=True, conflicts=conflicts, kept=tuple(kept), ticket=tuple(ticket))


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

# ---- A clean update (GRPH-3562, P170) -------------------------------------------------------
#
# A trial merge with no conflict (or conflicts whose target version is exactly what we sent)
# becomes one update PR in our repository, on a branch named for the target commit. At most
# one update PR is open at a time: a restart continues with it, and a target that moved adds
# its commits to that PR and tests the new head again. The open listing has to be read
# before a new PR is opened; an unreadable list is not "none". The PR is merged with a
# real merge commit only after tests pass — the repository's CI when it has any, otherwise
# the project's test command. With neither, or when auto-merge is off, it waits for a person.

#: Prefix for an update PR's branch. The first one is named for the target commit.
UPDATE_BRANCH_PREFIX = "gbfleet/target-update-"
#: Hidden marker kept in the PR body. It is public text in this repository and is not
#: how a restarted watcher finds the PR: a fork can copy it onto a branch named `main`.
UPDATE_MARKER = "<!-- gbfleet:target-update -->"
#: How long the project's test command may run on the watcher's machine.
UPDATE_TEST_TIMEOUT = 3600.0
#: Rollup states that mean the repository has CI. `unknown` is not one of them:
#: an unreadable first read followed by `no_checks` is still a repository with no CI.
_REPO_CI_STATES = frozenset({"green", "red", "pending", "external"})

#: Statuses a clean-update attempt can end in.
UPDATE_MERGED = "merged"
UPDATE_PR_OPEN = "pr_open"
UPDATE_WAITING_PERSON = "waiting_for_person"
UPDATE_WAITING_TESTS = "waiting_for_tests"
UPDATE_TESTS_FAILED = "tests_failed"
UPDATE_NEEDS_WORK = "needs_work"
UPDATE_FAILED = "failed"
UPDATE_NO_UPDATE = "no_update"


@dataclass(frozen=True)
class UpdateOutcome:
    """What one clean-update attempt did or is waiting for."""

    status: str
    branch: str = ""
    url: str = ""
    head: str = ""
    target_commit: str = ""
    merged: bool = False
    waiting_for_person: bool = False
    tests_passed: bool | None = None
    test_command: str = ""
    reason: str = ""
    ticket: tuple[str, ...] = ()
    maintenance_ticket: str = ""

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "branch": self.branch,
            "url": self.url,
            "head": self.head,
            "target_commit": self.target_commit,
            "merged": bool(self.merged),
            "waiting_for_person": bool(self.waiting_for_person),
            "tests_passed": self.tests_passed,
            "test_command": self.test_command,
            "reason": self.reason,
            "ticket": list(self.ticket),
            "maintenance_ticket": self.maintenance_ticket,
        }


def update_branch_name(target_commit: str) -> str:
    """The branch an update PR is opened from: named for the target commit."""
    return f"{UPDATE_BRANCH_PREFIX}{str(target_commit or '').strip()[:12]}"


def _is_ancestor(repo_path: Path | str, ancestor: str, descendant: str) -> bool | None:
    if not ancestor or not descendant:
        return None
    try:
        done = _git(repo_path, "merge-base", "--is-ancestor", ancestor, descendant, timeout=30.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    return None


def is_our_update_pr(row: dict, integration_branch: str) -> bool:
    """A PR this repository opened for an update of `integration_branch`.

    All three have to hold. `isCrossRepository` is false only when the listing said so:
    a missing or unreadable value is not ours. The base is the integration branch. The
    head branch carries `UPDATE_BRANCH_PREFIX`. The body marker is not one of them.
    """
    if row.get("isCrossRepository") is not False:
        return False
    branch = str(row.get("headRefName") or "")
    if not branch.startswith(UPDATE_BRANCH_PREFIX):
        return False
    return bool(integration_branch) and row.get("baseRefName") == integration_branch


def find_open_update_pr(repo_path: Path | str,
                        integration_branch: str) -> tuple[dict | None, str]:
    """`(pr, why the listing was not read)`.

    `(None, "")` is a listing that was read and holds no update PR of ours. `(None, reason)`
    is a listing that was not read: that is not "there is no update PR", and the caller
    opens nothing.
    """
    from . import propose as propose_mod

    try:
        rows, why = propose_mod.open_prs_read(repo_path)
    except Exception as exc:  # noqa: BLE001 — an unreadable list is not "open a sibling"
        return None, f"the open PR listing could not be read: {type(exc).__name__}"
    if rows is None:
        return None, why or "the open PR listing could not be read"
    for row in rows:
        if isinstance(row, dict) and is_our_update_pr(row, integration_branch):
            return row, ""
    return None, ""


def _body_names_target(body: str, target_commit: str) -> bool:
    """True when `body` has the exact target-commit line `_update_body` writes."""
    wanted = f"- Target commit: `{target_commit}`"
    return any(line.strip() == wanted for line in str(body or "").splitlines())


def find_closed_update_pr(repo_path: Path | str, integration_branch: str,
                          target_commit: str) -> tuple[dict | None, str]:
    """`(closed update PR declined for target, why the listing was not read)`.

    A person closing an update PR declines the target commit named in its body. That PR
    can be on a branch named for an earlier target (the PR grew with a later commit) or
    its branch may be gone, so closure is decided from the closed PRs themselves rather
    than the branch name (GRPH-3739). A listing that was not read is not "no closed PR".
    """
    from . import propose as propose_mod

    try:
        rows, why = propose_mod.closed_prs_read(repo_path, integration_branch)
    except Exception as exc:  # noqa: BLE001 — an unreadable list is not "open a sibling"
        return None, f"the closed PR listing could not be read: {type(exc).__name__}"
    if rows is None:
        return None, why or "the closed PR listing could not be read"
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("state") or "").upper() != "CLOSED":
            continue
        if not is_our_update_pr(row, integration_branch):
            continue
        if _body_names_target(str(row.get("body") or ""), target_commit):
            return row, ""
    if len(rows) >= propose_mod.CLOSED_UPDATE_LIMIT:
        return None, "the closed update PR search is incomplete (full page)"
    return None, ""


def _fetch_update_head(repo_path: Path | str, branch: str, pr_head: str) -> str:
    """The existing update branch's head commit, locally or fetched from origin."""
    if pr_head and _commit(repo_path, pr_head):
        return _commit(repo_path, pr_head)
    ref = f"refs/gbfleet/update/{branch}"
    ok, _detail = _fetch_into_repo(repo_path, "origin", branch, ref, 120.0, "update")
    if ok:
        head = _commit(repo_path, ref)
        if head:
            return head
    return _commit(repo_path, branch)


def _origin_update_head(repo_path: Path | str, branch: str) -> str:
    """The head of `branch` already on origin, fetched into the private update ref, or ''."""
    ref = f"refs/gbfleet/update/{branch}"
    ok, _detail = _fetch_into_repo(repo_path, "origin", branch, ref, 120.0, "update")
    return _commit(repo_path, ref) if ok else ""


def _update_merge_parents(repo_path: Path | str, head: str) -> list[str]:
    """The parents of `head`, in order; empty when it is not a commit here."""
    try:
        done = _git(repo_path, "rev-list", "--parents", "-n", "1", head, timeout=30.0)
    except (OSError, subprocess.SubprocessError):
        return []
    if done.returncode != 0:
        return []
    parts = (done.stdout or "").split()
    if not parts or _commit(repo_path, parts[0]) != _commit(repo_path, head):
        return []
    return [str(part) for part in parts[1:]]


def _update_head_in_chain(repo_path: Path | str, head: str, target: str,
                          integration_head: str, seen: frozenset[str] = frozenset()) -> bool:
    """True when `head` is a merge of the target and our integration branch, or of a
    previous such update head and our integration branch (GRPH-3738, GRPH-3739)."""
    head = _commit(repo_path, head)
    if not head or head in seen:
        return False
    seen = seen | {head}
    parents = _update_merge_parents(repo_path, head)
    if len(parents) != 2:
        return False
    first, second = (_commit(repo_path, p) for p in parents)
    if not first or not second:
        return False
    for update_parent, other in ((first, second), (second, first)):
        if update_parent == target and _is_ancestor(repo_path, other, integration_head) is True:
            return True
        if (_is_ancestor(repo_path, other, integration_head) is True
                and _update_head_in_chain(
                    repo_path, update_parent, target, integration_head, seen)):
            return True
    return False


def _recoverable_update_head(repo_path: Path | str, head: str, target_commit: str,
                             integration_head: str) -> tuple[bool, str]:
    """Whether `head` is a merge chain a previous pass pushed for this target commit.

    Each merge in the chain joins the target (or a previous update head) with a commit in
    the integration branch's history, so a GRPH-3738 head that merged our moved branch
    into the update is still recoverable. Anything else is not a head this update may
    reuse, and the branch is left alone.
    """
    parents = _update_merge_parents(repo_path, head)
    if len(parents) != 2:
        return False, "does not hold a two-parent merge commit"
    target = _commit(repo_path, target_commit)
    if not target or not _update_head_in_chain(
            repo_path, head, target, integration_head):
        return False, "its merge is not of this target commit"
    return True, ""


def _push_update_branch(repo_path: Path | str, head: str, branch: str,
                        timeout: float = 120.0) -> tuple[bool, str]:
    """Push `head` to `refs/heads/<branch>` on origin.

    Refuses any branch that does not start with `UPDATE_BRANCH_PREFIX`. A lookup that
    picked the integration branch, or a fork's branch of that name, must not be able to
    move it (GRPH-3562).
    """
    from .worktree import git_env

    branch = str(branch or "")
    if not branch.startswith(UPDATE_BRANCH_PREFIX):
        return False, "refusing to push a branch that is not an update branch"
    try:
        done = _git(
            repo_path, "push", "--quiet", "origin", f"{head}:refs/heads/{branch}",
            timeout=timeout, env=git_env(repo_path),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"git push could not run: {type(exc).__name__}"
    if done.returncode != 0:
        said = "\n".join(part for part in (done.stderr, done.stdout) if part).strip()
        return False, said.replace("\n", " ")[:300] or f"git push exited {done.returncode}"
    return True, ""


#: Names the test command must not see, on top of the `GBFLEET_` / `GRAPHBAN_` / `GBAN_`
#: prefixes. `SERVICE_ONLY_ENV` is included by the prefix and named again so a future
#: service variable that does not use it is still dropped.
_UPDATE_TEST_SECRET_PREFIXES = ("GBFLEET_", "GRAPHBAN_", "GBAN_")
_UPDATE_TEST_SECRET_NAMES = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN"})


def update_test_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment the project's test command runs in.

    The command runs the target's code as the watcher's user, so it keeps PATH and HOME
    and loses the watcher's server keys and forge tokens.
    """
    import os

    from .spawn import SERVICE_ONLY_ENV

    source = os.environ if base is None else base
    drop = _UPDATE_TEST_SECRET_NAMES | set(SERVICE_ONLY_ENV)
    return {
        key: value for key, value in source.items()
        if key not in drop and not key.startswith(_UPDATE_TEST_SECRET_PREFIXES)
    }


def run_update_tests(repo_path: Path | str, commit: str, command: str, *,
                     timeout: float = UPDATE_TEST_TIMEOUT) -> dict:
    """Run the project's test command on `commit` in a temporary detached worktree.

    The checkout's own branch is never moved. The command gets `update_test_environment`,
    not this process's environment: the code under test was just fetched from a repository
    we do not control. Returns `{ran, passed, returncode, detail}`; `passed` is False when
    the command failed or could not run, never a guess from a clean worktree.
    """
    import shutil
    import tempfile

    command = str(command or "").strip()
    if not command:
        return {"ran": False, "passed": None, "returncode": None, "detail": "",
                "output": ""}
    if not commit:
        return {"ran": False, "passed": False, "returncode": None,
                "detail": "no update commit to test", "output": ""}
    root = tempfile.mkdtemp(prefix="gbfleet-update-test-")
    work = Path(root) / "checkout"
    added = False
    try:
        add = _git(repo_path, "worktree", "add", "--detach", "--quiet", str(work), commit,
                   timeout=120.0)
        if add.returncode != 0:
            said = (add.stderr or add.stdout or "").strip()
            return {"ran": False, "passed": False, "returncode": None,
                    "detail": f"could not check out the update commit: {said[:200]}",
                    "output": ""}
        added = True
        try:
            done = subprocess.run(  # nosec B602 — the project's stored test command is a shell command
                command, shell=True, cwd=str(work), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
                env=update_test_environment(),
            )
        except subprocess.TimeoutExpired:
            return {"ran": True, "passed": False, "returncode": -1,
                    "detail": f"timed out after {timeout:g}s", "output": ""}
        except OSError as exc:
            return {"ran": True, "passed": False, "returncode": 1,
                    "detail": f"could not run: {type(exc).__name__}", "output": ""}
        output = "\n".join(part for part in (done.stdout, done.stderr) if part).strip()
        return {
            "ran": True,
            "passed": done.returncode == 0,
            "returncode": done.returncode,
            "detail": output[-2000:],
            "output": output,
        }
    finally:
        if added:
            try:
                _git(repo_path, "worktree", "remove", "--force", str(work), timeout=60.0)
            except (OSError, subprocess.SubprocessError):
                pass
        shutil.rmtree(root, ignore_errors=True)


def project_test_command(client) -> str:
    """The project's stored no-CI test command, or "" when none or unreadable."""
    if client is None:
        return ""
    try:
        ctx = client.call("get_context") or {}
    except Exception:  # noqa: BLE001 — no command is not "the suite passed"
        return ""
    if not isinstance(ctx, dict):
        return ""
    return str(ctx.get("test_command") or "").strip()


def _update_body(look: TargetLook, head: str, tests_text: str,
                 result_text: str = "") -> str:
    lines = [
        f"Update `{look.integration_branch}` with `{look.target_repo} {look.target_branch}`.",
        "",
        f"- Target commit: `{look.target_commit}`",
        f"- Commits behind: {look.behind}",
        f"- Update commit: `{head}`",
        f"- Tests: {tests_text}",
    ]
    if result_text:
        lines.append(f"- Status: {result_text}")
    lines += ["", UPDATE_MARKER]
    return "\n".join(lines) + "\n"


def _names_a_test(found: str) -> bool:
    """Whether an ERROR line names a test file or node rather than a setup error sentence."""
    text = str(found or "").strip()
    if not text or " " in text.split("::", 1)[0]:
        return False
    if "::" in text:
        return True
    head = text.split(" - ", 1)[0].strip()
    return ("/" in head or head.endswith((".py", ".js", ".ts", ".tsx", ".rs", ".go"))
            or head.startswith("test"))


def parse_failing_tests(detail: str) -> list[str]:
    """Test names from a failed test command's output, in order, deduplicated.

    Read pytest summaries and verbose failures, and unittest's `FAIL:` and `ERROR:` lines.
    Pytest uses `] - ` between a parameterized node and its reason. That sequence inside
    an ID is ambiguous in the output, so the first occurrence ends the name.
    The caller names the failed command when there are no recognized tests.
    """
    import re

    # Forced colour (`--color=yes`, FORCE_COLOR, PY_COLORS) puts escape codes at line starts.
    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)",
                   "", str(detail or ""))
    names: dict[str, None] = {}
    for raw in plain.splitlines():
        line = raw.strip()
        if line.startswith(("FAIL: ", "ERROR: ")):
            found = line.partition(": ")[2].strip()
        elif line.startswith(("FAILED ", "ERROR ")):
            summary = line.partition(" ")[2]
            found = summary.partition(" - ")[0]
            if "[" in found:
                end = summary.find("] - ", found.index("["))
                found = summary[:end + 1] if end >= 0 else summary
            found = found.strip()
            if not _names_a_test(found):
                continue
        else:
            verbose = re.fullmatch(
                r"(.+::.+) FAILED(?: \(.*\)| - .+)?(?:\s+\[\s*\d+%\])?", line
            )
            if not verbose or not _names_a_test(verbose[1]):
                continue
            found = verbose[1]
        if found:
            names[found] = None
    return list(names)


def _visible_surrogates(text: str) -> str:
    """Turn lone surrogate code points into visible escapes so UTF-8 can encode the name.

    Git paths read with surrogateescape hold raw bytes as U+DC80..U+DCFF; each becomes its
    byte escape (`\\xff`). Any other lone surrogate becomes `\\uXXXX`. A valid surrogate
    pair is left alone because it encodes as UTF-8.
    """
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        code = ord(text[index])
        if (0xD800 <= code <= 0xDBFF and index + 1 < length
                and 0xDC00 <= ord(text[index + 1]) <= 0xDFFF):
            out.append(text[index:index + 2])
            index += 2
            continue
        if 0xDC80 <= code <= 0xDCFF:
            out.append(f"\\x{code - 0xDC00:02x}")
        elif 0xD800 <= code <= 0xDFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(text[index])
        index += 1
    return "".join(out)


def _report_update_problem(client, *, repo: str, look: TargetLook,
                           target_commit: str, conflict_files=(),
                           failing_tests=(), log: Callable[[str], None] = print) -> str:
    """File or update the one maintenance ticket for this update problem; return its key.

    The server owns deduplication: while the ticket is open, a newer target commit updates
    it instead of filing another. No client (a local run or a test without a server) is
    not an error; the caller still reports that work is needed. Names that are not valid
    UTF-8 arrive as lone surrogates; each is shown as its visible escape before posting,
    so the payload can be encoded. The merge code keeps the exact Git names.
    """
    reporter = getattr(client, "post_update_problem", None) if client is not None else None
    if not callable(reporter):
        return ""
    try:
        reply = reporter(
            repo=repo, target_repo=look.target_repo, target_branch=look.target_branch,
            target_commit=target_commit,
            conflict_files=[_visible_surrogates(name) for name in conflict_files],
            failing_tests=[_visible_surrogates(name) for name in failing_tests],
        )
    except Exception as exc:  # noqa: BLE001 — an unreachable server never hides the failure
        log(f"watcher: maintenance ticket could not be filed ({exc})")
        return ""
    if not isinstance(reply, dict):
        return ""
    return str(reply.get("item") or "")


def _merge_integration_into_head(
        repo_path: Path, *, head: str, integration_head: str,
        integration_branch: str, look: TargetLook, target_commit: str, branch: str,
        url: str, kept: tuple[str, ...] = ()) -> tuple[str, UpdateOutcome | None]:
    """Merge our integration commit into an open update head. Does not push.

    Returns ``(new_head, None)`` when the two-parent merge commit was written, or
    ``("", outcome)`` when our branch conflicts or the merge could not be written.
    `kept` are conflicted files whose target version we sent: our branch's version is
    kept there instead of naming them in a ticket.
    """
    # A concurrent look can fetch a new tip between any two Git calls. The
    # conflict check, tree and second parent must all use the same commit.
    conflicts = _conflicted_paths(repo_path, head, integration_head)
    if conflicts is None:
        return "", UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, url=url,
                                 reason="the merge with our branch could not be checked")
    kept_set = set(kept)
    remaining = [path for path in conflicts if path not in kept_set]
    if remaining:
        return "", UpdateOutcome(
            status=UPDATE_NEEDS_WORK, target_commit=target_commit, branch=branch,
            url=url, ticket=tuple(remaining),
            reason="our branch conflicts with the update in " + ", ".join(remaining),
        )
    code, integration_tree = _merge_tree(repo_path, head, integration_head)
    if code not in (0, 1) or not integration_tree:
        return "", UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, url=url,
                                 reason="the merge with our branch wrote no tree")
    if conflicts:
        integration_tree = _tree_keeping_ours(
            repo_path, integration_tree, integration_head,
            [path for path in conflicts if path in kept_set],
        )
        if not integration_tree:
            return "", UpdateOutcome(
                status=UPDATE_FAILED, target_commit=target_commit, branch=branch,
                url=url, reason="the merge with our branch wrote no tree")
    integration_message = (
        f"Merge {integration_branch} ({integration_head[:12]}) into update "
        f"{look.target_repo} {look.target_branch} ({target_commit[:12]})"
    )
    integrated = commit_merge(
        repo_path, integration_tree, head, integration_head, integration_message)
    if not integrated:
        return "", UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, url=url,
                                 reason="the merge with our branch could not be written")
    return integrated, None


def clean_update(client, *, repo: Path | str, directory: Path | str,
                 setting: dict, look: TargetLook,
                 sent: dict[str, str | list[str]] | None = None,
                 test_command: str | None = None,
                 log: Callable[[str], None] = print,
                 test_timeout: float = UPDATE_TEST_TIMEOUT) -> UpdateOutcome:
    """Carry out one clean update for a target look (GRPH-3562, P170).

    Only a look whose trial merge has no conflict (or whose conflicts are all resolved by
    keeping our version after a squash) is a clean update. It builds a real two-parent merge
    commit, pushes the update branch, opens or continues the one update PR through
    `propose`, records the current test result on that PR and merges with a merge commit
    only when the tests on THIS head passed and the setting allows automatic merging.
    """
    from . import propose as propose_mod

    repo_path = Path(repo)
    repo_key = str(setting.get("repo") or look.repo or "").strip()
    target_commit = str(look.target_commit or "").strip()
    integration_branch = str(look.integration_branch or "").strip()
    if look.failed:
        return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                             reason=f"look failed: {getattr(look, 'reason', '') or 'unknown'}")
    if not integration_branch:
        return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                             reason="no integration branch to update")
    if look.behind == 0:
        return UpdateOutcome(status=UPDATE_NO_UPDATE, target_commit=target_commit,
                             reason="integration branch already has the target commit")
    if not target_commit:
        return UpdateOutcome(status=UPDATE_FAILED, reason="look has no target commit")
    target_ref = _TARGET_REF.format(slug=_github_slug(look.target_repo),
                                    branch=look.target_branch)
    integration_ref = _INTEGRATION_REF.format(branch=integration_branch)
    integration_head = _commit(repo_path, integration_ref)
    if not integration_head:
        return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                             reason=f"integration branch {integration_branch!r} is not fetched")
    sent_loader = None
    if sent is None and client is not None:
        read_sent = getattr(client, "get_sent_files", None)
        if callable(read_sent):
            sent_loader = lambda: read_sent(repo=repo_key)

    # The stored command is the suite only where the repository has no CI.
    command = (project_test_command(client) if test_command is None
               else str(test_command or "").strip())

    existing, unread = find_open_update_pr(repo_path, integration_branch)
    if unread:
        return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit, reason=unread)
    url = ""
    branch = ""
    base_ref = integration_head
    previous_head = ""
    origin_head = ""
    if existing:
        branch = str(existing.get("headRefName") or "").strip()
        url = str(existing.get("url") or "").strip()
        previous_head = _fetch_update_head(repo_path, branch, str(existing.get("headRefOid") or ""))
        if not branch or not previous_head:
            return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, url=url,
                                 reason="the open update PR's branch head could not be read")
        base_ref = previous_head
    else:
        branch = update_branch_name(target_commit)
        # A person who closed this target's update PR declined it, whatever the branch is
        # called or whether it still exists. Check that before validating a recovery head.
        declined, closed_unread = find_closed_update_pr(
            repo_path, integration_branch, target_commit)
        if closed_unread:
            return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 reason=closed_unread)
        if declined:
            closed_branch = str(declined.get("headRefName") or "").strip()
            closed_url = str(declined.get("url") or "").strip()
            closed_number = declined.get("number")
            label = f"#{closed_number} ({closed_url})" if closed_number else closed_url
            return UpdateOutcome(
                status=UPDATE_WAITING_PERSON, target_commit=target_commit,
                branch=closed_branch or branch, url=closed_url,
                head=str(declined.get("headRefOid") or "").strip(),
                waiting_for_person=True,
                reason=f"update PR {label} was closed; waiting for a person",
            )
        # A previous pass may have pushed the branch and then stopped before the PR was
        # opened. Reuse that merge head instead of writing a new one that cannot fast-forward.
        origin_head = _origin_update_head(repo_path, branch)
        if origin_head:
            recoverable, why = _recoverable_update_head(
                repo_path, origin_head, target_commit, integration_head)
            if not recoverable:
                return UpdateOutcome(
                    status=UPDATE_FAILED, target_commit=target_commit, branch=branch,
                    head=origin_head,
                    reason=f"update branch {branch} already exists on origin and {why}",
                )
            base_ref = origin_head

    # Build the merge commit (or reuse the existing head when it already has the target).
    if existing and _is_ancestor(repo_path, target_commit, previous_head) is True:
        head = previous_head
        resolved = ConflictResolution(checked=True)
    elif not existing and origin_head:
        head = origin_head
        resolved = ConflictResolution(checked=True)
    else:
        resolved = resolve_squash_conflicts(
            repo_path, target_ref, base_ref, sent, sent_loader=sent_loader)
        if not resolved.checked:
            return UpdateOutcome(
                status=UPDATE_FAILED, target_commit=target_commit,
                branch=branch, url=url,
                reason=resolved.sent_error or "the trial merge could not be checked",
            )
        if not resolved.clean:
            maintenance = _report_update_problem(
                client, repo=repo_key, look=look, target_commit=target_commit,
                conflict_files=resolved.ticket, log=log,
            ) if resolved.ticket else ""
            return UpdateOutcome(
                status=UPDATE_NEEDS_WORK, target_commit=target_commit, branch=branch,
                url=url, ticket=resolved.ticket, maintenance_ticket=maintenance,
                reason=("conflicts in " + ", ".join(resolved.ticket)
                        + " need a maintenance ticket" if resolved.ticket
                        else "the trial merge needs work"),
            )
        if not resolved.tree:
            return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, url=url, reason="no merge tree was produced")
        message = (f"Merge {look.target_repo} {look.target_branch} "
                   f"({target_commit[:12]}) into {integration_branch}")
        head = commit_merge(repo_path, resolved.tree, base_ref, target_ref, message)
        if not head:
            return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, url=url,
                                 reason="the update merge commit could not be written")

    # An open update PR can conflict with our current integration branch even before a
    # merge is attempted: a repository with CI never merges our branch into the PR, and a
    # repository without CI must report before it can retry. File or update the one
    # maintenance ticket for the files that still need work; files whose target version
    # we sent are kept out of it.
    integration_kept: tuple[str, ...] = ()
    if existing and _is_ancestor(repo_path, integration_head, head) is not True:
        resolution = _resolve_integration_conflicts(
            repo_path, head=head, integration_head=integration_head,
            target_ref=target_ref, sent=sent, sent_loader=sent_loader,
        )
        if not resolution.checked:
            if resolution.sent_error:
                log(f"watcher: {resolution.sent_error}")
            return UpdateOutcome(
                status=UPDATE_FAILED, target_commit=target_commit, branch=branch, url=url,
                reason=resolution.sent_error
                or "the merge with our branch could not be checked",
            )
        if resolution.ticket:
            maintenance = _report_update_problem(
                client, repo=repo_key, look=look, target_commit=target_commit,
                conflict_files=resolution.ticket, log=log,
            )
            return UpdateOutcome(
                status=UPDATE_NEEDS_WORK, target_commit=target_commit, branch=branch,
                url=url, ticket=resolution.ticket, maintenance_ticket=maintenance,
                reason="our branch conflicts with the update in "
                       + ", ".join(resolution.ticket),
            )
        integration_kept = resolution.kept

    def blocked_outcome(outcome: UpdateOutcome) -> UpdateOutcome:
        if outcome.status == UPDATE_NEEDS_WORK and outcome.ticket:
            maintenance = _report_update_problem(
                client, repo=repo_key, look=look, target_commit=target_commit,
                conflict_files=outcome.ticket, log=log,
            )
            if maintenance:
                return replace(outcome, maintenance_ticket=maintenance)
        return outcome

    def integration_moved() -> UpdateOutcome | None:
        if _commit(repo_path, integration_ref) == integration_head:
            return None
        return UpdateOutcome(
            status=UPDATE_WAITING_TESTS, target_commit=target_commit, branch=branch,
            head=head, url=url, test_command=command,
            reason=f"integration branch {integration_branch} moved; retry on the next look",
        )

    # An open update PR can fall behind our integration branch after it was opened. Where
    # the repository has no CI and the project stores a test command, merge our current
    # branch into the update head before that command runs, so the combination that lands
    # is the one tested (GRPH-3738). A repository with CI keeps its current behaviour: our
    # branch moving does not push to the update PR. `early_state` is kept for the later
    # read: an unknown first rollup must not be treated as proof the repository has CI.
    early_state = ""
    if (existing and command
            and _is_ancestor(repo_path, integration_head, head) is not True):
        early_state, early_head = "unknown", ""
        try:
            early_state, early_head, _early_failing = propose_mod.ci_rollup(
                repo_path, url, for_update=True)
        except Exception:  # noqa: BLE001 — unreadable CI is not "no CI"
            early_state, early_head = "unknown", ""
        if early_state == "no_checks" and propose_mod.same_commit(early_head, previous_head):
            integrated, blocked = _merge_integration_into_head(
                repo_path, head=head,
                integration_head=integration_head, integration_branch=integration_branch,
                look=look, target_commit=target_commit, branch=branch, url=url,
                kept=integration_kept,
            )
            if blocked is not None:
                return blocked_outcome(blocked)
            head = integrated
            if moved := integration_moved():
                return moved

    # Publish the branch when it is new or its head moved.
    already_on_origin = bool(origin_head) and head == origin_head
    if (not existing and not already_on_origin) or (existing and head != previous_head):
        pushed, push_detail = _push_update_branch(repo_path, head, branch)
        if not pushed:
            return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, head=head, url=url,
                                 reason=f"update branch was not pushed: {push_detail}")

    initial_body = _update_body(look, head, "not run yet")
    title = f"Update from {look.target_repo} {look.target_branch}"
    if existing:
        if not url:
            return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, head=head,
                                 reason="the open update PR has no URL")
    else:
        opened = propose_mod.propose(
            repo_path, branch, integration_branch, title=title, body=initial_body,
            head=head, draft=False,
        )
        if getattr(opened, "declined", False) and opened.url:
            return UpdateOutcome(
                status=UPDATE_WAITING_PERSON, target_commit=target_commit,
                branch=branch, url=opened.url, head=head, waiting_for_person=True,
                reason=str(opened.reason),
            )
        if not opened.url:
            return UpdateOutcome(status=UPDATE_FAILED, target_commit=target_commit,
                                 branch=branch, head=head,
                                 reason=f"update PR was not opened: {opened.reason}")
        url = opened.url

    # A command that passes does not override a red, pending or third-party CI result, and
    # it is not run when CI has already spoken for this head.
    auto_merge = setting.get("auto_merge") is True
    try:
        ci_state, ci_head, failing = propose_mod.ci_rollup(repo_path, url, for_update=True)
        all_failing = [str(name) for name in (
            getattr(propose_mod.ci_rollup, "failing_names", None) or []) if str(name)]
    except Exception:  # noqa: BLE001 — unreadable CI is not a pass and not "no CI"
        ci_state, ci_head, failing = "unknown", "", ""
        all_failing = []
    same_head = bool(ci_head) and propose_mod.same_commit(ci_head, head)
    no_ci = ci_state == "no_checks" and same_head
    tests_passed: bool | None = None
    waiting_person = False
    failing_problems: list[str] = []
    if not no_ci:
        if ci_state == "green" and same_head:
            tests_passed = True
            tests_text = "repository CI passed"
            status_reason = ""
        elif ci_state == "red" and same_head:
            tests_passed = False
            tests_text = f"repository CI failed ({failing or 'a job'})"
            status_reason = tests_text
            failing_problems = all_failing or ([str(failing)] if failing else ["repository CI"])
        elif ci_state == "external" and same_head:
            tests_passed = False
            tests_text = f"repository CI passed, but {failing or 'a check'} failed"
            status_reason = tests_text
            failing_problems = (all_failing
                                or ([str(failing)] if failing else ["repository CI check"]))
        elif ci_state == "unknown":
            tests_text = "could not read repository CI; waiting for a successful read"
            status_reason = tests_text
        elif ci_head and not same_head:
            tests_passed = None
            tests_text = "waiting for repository CI on the new head"
            status_reason = tests_text
        else:
            tests_passed = None
            tests_text = "waiting for repository CI"
            status_reason = tests_text
    elif command:
        # The early rollup can be unknown while this one is no_checks. That skipped
        # the integration and then ran the stored command and merged the stale head,
        # including past a conflict (GRPH-3738). Both the command and the merge require
        # our integration commit to already be in `head`, whichever read said no_checks.
        # A read that already saw repository CI does not grow the update branch.
        if _is_ancestor(repo_path, integration_head, head) is not True:
            if early_state in _REPO_CI_STATES:
                tests_passed = None
                tests_text = (
                    "the update head does not contain our branch; "
                    "not running the stored command"
                )
                status_reason = tests_text
            else:
                integrated, blocked = _merge_integration_into_head(
                    repo_path, head=head,
                    integration_head=integration_head,
                    integration_branch=integration_branch, look=look,
                    target_commit=target_commit, branch=branch, url=url,
                    kept=integration_kept,
                )
                if blocked is not None:
                    return blocked_outcome(blocked)
                head = integrated
                if moved := integration_moved():
                    return moved
                pushed, push_detail = _push_update_branch(repo_path, head, branch)
                if not pushed:
                    return UpdateOutcome(
                        status=UPDATE_FAILED, target_commit=target_commit,
                        branch=branch, head=head, url=url,
                        reason=f"update branch was not pushed: {push_detail}",
                    )
        if _is_ancestor(repo_path, integration_head, head) is True:
            if moved := integration_moved():
                return moved
            result = run_update_tests(repo_path, head, command, timeout=test_timeout)
            if not result["ran"]:
                tests_passed = None
                tests_text = f"`{command}` could not run: {result['detail']}"
                status_reason = tests_text
            elif result["passed"]:
                tests_passed = True
                tests_text = f"`{command}` passed"
                status_reason = ""
            else:
                tests_passed = False
                tests_text = f"`{command}` failed (exit {result['returncode']})"
                status_reason = tests_text
                failing_problems = parse_failing_tests(
                    result.get("output") or result.get("detail") or ""
                ) or [f"`{command}` failed (exit {result['returncode']})"]
        elif early_state not in _REPO_CI_STATES:
            tests_passed = None
            tests_text = (
                "the update head does not contain our branch; "
                "not running the stored command"
            )
            status_reason = tests_text
    else:
        tests_passed = None
        tests_text = "no CI and no test command; waiting for a person"
        status_reason = tests_text

    # A repository with CI never merges our branch into the update PR. When the only
    # integration conflicts are files whose target version we sent, no ticket is filed
    # and nothing is pushed, so without this the PR stays conflicting and CI keeps
    # reading as pending. Name the conflicting files and wait for a person (GRPH-3743).
    integration_blocker = ""
    has_ci = (ci_state in _REPO_CI_STATES or early_state in _REPO_CI_STATES)
    if (integration_kept and has_ci
            and _is_ancestor(repo_path, integration_head, head) is not True):
        integration_blocker = (
            "our branch conflicts with the update in "
            + ", ".join(integration_kept)
            + "; waiting for a person to resolve it"
        )

    if integration_blocker:
        tests_passed = None
        waiting_person = True
        status_reason = integration_blocker
    elif tests_passed is True and not auto_merge:
        waiting_person = True
        status_reason = "tests passed; waiting for a person to merge"
    elif no_ci and not command:
        waiting_person = True
        status_reason = "no CI and no test command; waiting for a person"
    elif tests_passed is None and not auto_merge:
        waiting_person = True
        if not status_reason:
            status_reason = "clean updates do not merge by themselves; waiting for a person"

    final_body = _update_body(look, head, tests_text, status_reason)
    pr, why = propose_mod.read_update_pr(
        repo_path, url, branch=branch, base=integration_branch, head=head,
    )
    if pr is None or pr.get("state") != "OPEN":
        return UpdateOutcome(
            status=UPDATE_FAILED, target_commit=target_commit, branch=branch, head=head,
            url=url, tests_passed=tests_passed, test_command=command,
            reason=why or "update PR is no longer open",
        )
    edited, edit_detail = propose_mod.edit_pr_body(repo_path, url, body=final_body)
    if not edited:
        return UpdateOutcome(
            status=UPDATE_FAILED, target_commit=target_commit, branch=branch, head=head,
            url=url, tests_passed=tests_passed, test_command=command, reason=edit_detail,
        )

    # A stored-command pass is not a reason to merge a head that lacks our branch.
    # CI green on the published head is unchanged: that path is not `no_ci`.
    local_has_our_branch = (
        not no_ci or _is_ancestor(repo_path, integration_head, head) is True
    )
    if tests_passed is True and auto_merge and local_has_our_branch:
        if no_ci and (moved := integration_moved()):
            return moved
        merged = propose_mod.merge_update(
            repo_path, url, branch=branch, base=integration_branch, head=head,
            item_id=repo_key or branch,
        )
        if merged.ok:
            log(f"watcher: update PR {merged.url or url} merged for {look.target_repo} "
                f"{look.target_branch} at {target_commit[:12]}")
            return UpdateOutcome(
                status=UPDATE_MERGED, branch=branch, url=merged.url or url, head=head,
                target_commit=target_commit, merged=True, tests_passed=True,
                test_command=command,
            )
        if merged.pending:
            return UpdateOutcome(
                status=UPDATE_WAITING_TESTS, branch=branch, url=url, head=head,
                target_commit=target_commit, tests_passed=True, test_command=command,
                reason=merged.reason,
            )
        status = UPDATE_FAILED if not merged.skipped else UPDATE_WAITING_PERSON
        return UpdateOutcome(
            status=status, branch=branch, url=url, head=head, target_commit=target_commit,
            waiting_for_person=status == UPDATE_WAITING_PERSON, tests_passed=True,
            test_command=command, reason=merged.reason,
        )

    if tests_passed is True:
        waiting_person = True
        status_reason = "tests passed; waiting for a person to merge"
    maintenance = ""
    failing_ticket: tuple[str, ...] = ()
    if tests_passed is False:
        status = UPDATE_TESTS_FAILED
        failing_ticket = tuple(failing_problems)
        maintenance = _report_update_problem(
            client, repo=repo_key, look=look, target_commit=target_commit,
            failing_tests=failing_problems, log=log,
        )
    elif waiting_person:
        status = UPDATE_WAITING_PERSON
    elif tests_passed is None:
        status = UPDATE_WAITING_TESTS
    else:
        status = UPDATE_PR_OPEN
    log(f"watcher: update PR {url} at {head[:12]} for {look.target_repo} "
        f"{look.target_branch}: {status}"
        + (f" ({status_reason})" if status_reason else ""))
    return UpdateOutcome(
        status=status, branch=branch, url=url, head=head, target_commit=target_commit,
        waiting_for_person=waiting_person, tests_passed=tests_passed, test_command=command,
        reason=status_reason, ticket=failing_ticket, maintenance_ticket=maintenance,
    )


def target_branch_counts(directory: Path | str, _repo: str, target_repo: str, *,
                         repo_path: Path | str = ".", default_branch: str = "",
                         now: datetime | None = None, timeout: float = 30.0) -> list[dict] | None:
    """Cached branch counts for one target, refreshed at most once every 6 hours.

    The second argument is the source checkout that asked. It does not select the cache:
    two sources that pass the same `directory` share one refresh for the target, and
    every watcher passes `branch_counts_cache_dir()` so they share it too. A failure is
    cached with its time, so a broken read is not retried on every watcher cycle.
    Returns the list of `{name, merged_count}` rows (busiest first, at most 20) or None
    when the last refresh could not read them.
    """
    import json

    path = branch_counts_cache_path(directory, target_repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the lock on a separate file so replacing the JSON never changes what
    # competing watchers lock. Closing the descriptor releases it on both platforms.
    with path.with_suffix(".lock").open("a+b") as lock:
        while True:
            try:
                hostos.lock_exclusive(lock.fileno())
                break
            except hostos.AlreadyLocked:
                time.sleep(0.05)

        # A watcher we waited for may have published a success or a failure.
        current = now or wall_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        cached = load_branch_counts_cache(directory, target_repo)
        if cached is not None and not branch_counts_due(
                cached.get("fetched_at") if isinstance(cached.get("fetched_at"), str) else None,
                now=current):
            value = cached.get("branches")
            return value if isinstance(value, list) else None
        branches = read_branch_merge_counts(
            target_repo, repo_path=repo_path, default_branch=default_branch,
            now=current, timeout=timeout)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "target_repo": target_repo,
            "fetched_at": current.isoformat(),
            "branches": branches,
        }, indent=2, sort_keys=True))
        tmp.replace(path)
        return branches


def target_capabilities(target_repo: str, *, repo_path: Path | str = ".",
                        repo: str = "", directory: Path | str | None = None,
                        metadata: dict | None = None,
                        now: datetime | None = None,
                        timeout: float = 30.0) -> tuple[bool | None, list[dict] | None]:
    """What the local GitHub login can tell about the target: `(can_open_pr, branches)`.

    One repository read supplies the PR answer and the target's default branch. Branch
    counts are refreshed at most every six hours per target when a cache `directory` is
    given (callers pass `branch_counts_cache_dir()`, one directory for every watcher);
    without one they are read now. The source `repo` does not partition that cache.
    Either answer is None when it could not be told.
    """
    supplied = metadata is not None
    if metadata is None:
        metadata = read_repository(target_repo, repo_path=repo_path, timeout=timeout)
    can = can_open_pr(target_repo, repo_path=repo_path, metadata=metadata, timeout=timeout)
    default_branch = str((metadata or {}).get("default_branch") or "")
    if supplied and not default_branch:
        # A missing default is an unanswered check. Do not ask again inside the look window.
        return can, None
    if directory is None:
        branches = read_branch_merge_counts(
            target_repo, repo_path=repo_path, default_branch=default_branch,
            now=now, timeout=timeout)
    else:
        branches = target_branch_counts(
            directory, repo or target_repo, target_repo, repo_path=repo_path,
            default_branch=default_branch, now=now, timeout=timeout)
    return can, branches
