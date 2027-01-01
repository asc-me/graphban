"""Reading a contribution target with the watcher person's GitHub login (GRPH-3556, P170).

The target repository is read and written with the GitHub login of the person who runs the
watcher, on that machine. The Graphban server never holds that login: the watcher checks
whether `gh` on this host can read the target and reports only the outcome and the time it
checked. A refused login reports the target unreadable, never up to date.
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
    try:
        import json

        data = json.loads((done.stdout or "").strip() or "{}")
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


def branch_counts_due(fetched_at: str | None, *, now: datetime | None = None,
                      every_seconds: int = BRANCH_COUNTS_REFRESH_SECONDS) -> bool:
    """Whether branch counts last refreshed at `fetched_at` may be refreshed now."""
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
                        now: datetime | None = None,
                        timeout: float = 30.0) -> tuple[bool | None, list[dict] | None]:
    """What the local GitHub login can tell about the target: `(can_open_pr, branches)`.

    One repository read supplies the PR answer and the target's default branch. Branch
    counts are refreshed at most every six hours per target when a cache `directory` is
    given (callers pass `branch_counts_cache_dir()`, one directory for every watcher);
    without one they are read now. The source `repo` does not partition that cache.
    Either answer is None when it could not be told.
    """
    metadata = read_repository(target_repo, repo_path=repo_path, timeout=timeout)
    can = can_open_pr(target_repo, repo_path=repo_path, metadata=metadata, timeout=timeout)
    default_branch = (str(metadata.get("default_branch") or "")
                      if isinstance(metadata, dict) else "")
    if directory is None:
        branches = read_branch_merge_counts(
            target_repo, repo_path=repo_path, default_branch=default_branch,
            now=now, timeout=timeout)
    else:
        branches = target_branch_counts(
            directory, repo or target_repo, target_repo, repo_path=repo_path,
            default_branch=default_branch, now=now, timeout=timeout)
    return can, branches
