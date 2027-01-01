"""Contribution methods from a checkout (GRPH-3558, P170).

`gban setup` asks GitHub whether the checkout's `origin` is a fork. When it is, setup names
the original repository, lists the target's branches by how many pull requests were merged
into each in the last 30 days, and suggests the busiest one. On a terminal it offers `fork`,
`follow` and `own` and stores the choice through the projects contribution route, signed in
as the person. Without a terminal it stores nothing and prints the command that would. A
setting already stored for this repository is left as it is: setup reports it and asks
nothing, on a terminal or not.

`gban contribution show` prints the stored setting and how far the integration branch (the
project's gitops base branch, or the repository's default branch when that is unset) is
from the target branch. `gban contribution set` changes the setting as a signed-in person
and keeps each stored field whose flag was not passed.

GitHub is read through the local `gh` login, the same way the watcher reads a contribution
target (GRPH-3556): the server never holds that login.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

from gban import output as out_mod
from gban.client import Refused
from gban.doctor import FAIL, PASS, UNKNOWN, _line

#: The four methods the server stores (`backend/app/services/contributions.py:METHODS`).
#: The CLI is a separate distribution and cannot import the service; the server still
#: refuses any value outside this set.
METHODS = ("own", "fork", "follow", "shared")
#: Methods that track a different target repository.
TARGETED_METHODS = ("fork", "follow")
GITHUB_HOST = "github.com"
MERGE_WINDOW_DAYS = 30
#: One GraphQL search page. GitHub's `search` connection refuses `first` above 100
#: (docs.github.com GraphQL pagination) and stops after 1,000 results altogether.
SEARCH_PAGE = 100
SEARCH_CAP = 1000
#: How many branches setup lists. The default branch is added even when it is outside this.
LISTED_BRANCHES = 20
_MERGED_SEARCH = """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: PAGE, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { baseRef { name } } }
  }
}
""".strip().replace("PAGE", str(SEARCH_PAGE))


class GitHubError(Exception):
    """A GitHub read through `gh` failed, or returned something unreadable."""


@dataclass(frozen=True)
class Fork:
    """A checkout's `origin` and the repository GitHub names as its parent."""

    origin: str
    parent: str
    default_branch: str = ""

    @property
    def origin_slug(self) -> str:
        return github_slug(self.origin)

    @property
    def parent_slug(self) -> str:
        return github_slug(self.parent)


@dataclass(frozen=True)
class BranchCount:
    """One target branch and how many PRs were merged into it in the window."""

    name: str
    merged: int
    is_default: bool = False


@dataclass(frozen=True)
class MergeCensus:
    """Merge counts for the branches setup lists, and whether GitHub's 1,000 cap applied."""

    counts: list[BranchCount]
    capped: bool
    scanned: int = 0


def _normalize_remote(value: str) -> str:
    from gban.setup import normalize_remote  # lazy: setup imports this module at load

    return normalize_remote(value or "")


def normalize_repo(value: str, *, field: str = "repository") -> str:
    """A repository address as `host/owner/name`, accepting an `owner/name` GitHub shorthand."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError(f"a {field} is needed")
    if re.fullmatch(r"[^/\s:]+/[^/\s]+", raw) and not raw.lower().startswith(f"{GITHUB_HOST}/"):
        raw = f"{GITHUB_HOST}/{raw}"
    normalized = _normalize_remote(raw)
    if not normalized:
        raise ValueError(
            f"{field} {value!r} is not a repository address like github.com/owner/name"
        )
    while normalized.endswith(".git"):
        normalized = normalized.removesuffix(".git")
    return normalized


def github_slug(address: str) -> str:
    """`owner/name` for a normalized GitHub address; "" for another host."""
    normalized = _normalize_remote(address)
    parts = normalized.split("/") if normalized else []
    if len(parts) == 3 and parts[0] == GITHUB_HOST:
        return f"{parts[1]}/{parts[2]}"
    return ""


def _run(runner, argv: list[str], *, cwd=None, timeout: int = 30):
    run = subprocess.run if runner is None else runner
    try:
        return run(argv, cwd=str(cwd) if cwd is not None else None, capture_output=True,
                   text=True, check=False, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitHubError(f"{argv[0]} could not run: {exc}") from exc


def _gh(args: list[str], *, cwd=None, runner=None, timeout: int = 30) -> str:
    done = _run(runner, ["gh", *args], cwd=cwd, timeout=timeout)
    if done.returncode != 0:
        said = ((getattr(done, "stderr", "") or getattr(done, "stdout", "") or "")
                .strip().splitlines())
        raise GitHubError(said[-1][:240] if said else f"gh exited {done.returncode}")
    return done.stdout or ""


def origin_address(repo: Path | str, *, runner=None) -> str:
    """The checkout's `origin` as `host/owner/name`, or "" when there is no usable origin."""
    done = _run(runner, ["git", "-C", str(repo), "remote", "get-url", "origin"],
                timeout=10)
    if done.returncode != 0:
        return ""
    return _normalize_remote((done.stdout or "").strip())


def repo_address(repo: Path | str, raw: str | None = None, *, runner=None) -> str:
    """The repository this command acts on: `--repo` when given, else the checkout's origin."""
    if raw and raw.strip():
        return normalize_repo(raw, field="repository")
    address = origin_address(repo, runner=runner)
    if not address:
        raise ValueError("this checkout has no usable `origin` remote; name one with --repo")
    return address


def local_branch(repo: Path | str = ".", *, runner=None) -> str:
    """The branch checked out at `repo`; "" on a detached HEAD or outside a checkout."""
    done = _run(runner, ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                timeout=10)
    if done.returncode != 0:
        return ""
    branch = (done.stdout or "").strip()
    return "" if branch == "HEAD" else branch


def detect_fork(repo: Path | str, *, runner=None) -> Fork | None:
    """Ask GitHub whether the checkout's origin is a fork, and name its original.

    Returns None when the origin is not a github.com repository or is not a fork. A GitHub
    call that fails raises GitHubError: "could not ask" is not "not a fork".
    """
    origin = origin_address(repo, runner=runner)
    slug = github_slug(origin)
    if not slug:
        return None
    raw = _gh(["api", f"repos/{slug}"], cwd=repo, runner=runner)
    try:
        data = json.loads(raw or "{}")
    except ValueError as exc:
        raise GitHubError(f"gh api repos/{slug} returned unreadable JSON: {exc}") from exc
    if not isinstance(data, dict) or not data.get("fork"):
        return None
    parent = data.get("parent")
    parent = parent if isinstance(parent, dict) else {}
    parent_name = str(parent.get("full_name") or "").strip()
    if not parent_name:
        raise GitHubError(f"GitHub says {slug} is a fork but names no parent repository")
    parent_address = normalize_repo(parent_name, field="target repository")
    default = str(parent.get("default_branch") or "").strip()
    if not default:
        parent_slug = github_slug(parent_address)
        default = _gh(["api", f"repos/{parent_slug}", "--jq", ".default_branch"],
                      cwd=repo, runner=runner).strip()
    return Fork(origin=origin, parent=parent_address, default_branch=default)


def _graphql(query: str, variables: dict, *, cwd=None, runner=None) -> dict:
    """One `gh api graphql` call. A GraphQL `errors` entry is a GitHubError, not data."""
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is None:
            continue
        args += ["-f", f"{key}={value}"]
    raw = _gh(args, cwd=cwd, runner=runner)
    try:
        body = json.loads(raw or "{}")
    except ValueError as exc:
        raise GitHubError(f"gh api graphql returned unreadable JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise GitHubError("gh api graphql returned no object")
    errors = body.get("errors")
    if errors:
        message = ""
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            message = str(errors[0].get("message") or "")
        raise GitHubError(message or "gh api graphql reported an error")
    data = body.get("data")
    if not isinstance(data, dict):
        raise GitHubError("gh api graphql returned no data")
    return data


def _listed(by_base: dict[str, int], default_branch: str) -> list[BranchCount]:
    """At most LISTED_BRANCHES, busiest first, plus the default branch even at 0."""
    merged = dict(by_base)
    if default_branch:
        merged.setdefault(default_branch, 0)
    rows = [
        BranchCount(name=name, merged=count, is_default=name == default_branch)
        for name, count in merged.items()
        if name
    ]
    ordered = sort_branches(rows)
    top = ordered[:LISTED_BRANCHES]
    if default_branch and not any(branch.name == default_branch for branch in top):
        top = [*top, next(branch for branch in ordered if branch.name == default_branch)]
    return top


def cap_sentence(census: MergeCensus) -> str:
    """Said when the search hit GitHub's 1,000-result cap; empty when the count is complete."""
    if not census.capped:
        return ""
    return "counts cover only the most recent 1000"


def branch_merge_counts(target: str, *, default_branch: str = "",
                        days: int = MERGE_WINDOW_DAYS, now: datetime | None = None,
                        cwd=None, runner=None) -> MergeCensus:
    """Branches to list, counted from one paged search of PRs merged in the last `days` days.

    GitHub search allows 30 requests a minute on the shared login, so this is one query
    paged at 100 (`baseRef` on each pull request), not one search per branch. The
    search stops at 1,000 results; `capped` then says the counts cover only the most
    recent 1,000. There is no merged-date sort, so `sort:updated-desc` asks for the most
    recently updated merged pull requests. A GitHub call that fails raises GitHubError
    rather than reporting zero merges.
    """
    slug = github_slug(normalize_repo(target, field="target repository"))
    if not slug:
        raise GitHubError(f"{target} is not a github.com repository")
    if not default_branch:
        default_branch = _gh(["api", f"repos/{slug}", "--jq", ".default_branch"],
                             cwd=cwd, runner=runner).strip()
    at = now or datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    since = (at - timedelta(days=days)).astimezone(timezone.utc).date().isoformat()
    # `sort:updated-desc` is the search qualifier that orders by last update. GitHub's
    # issue search has no merged-date sort; the 1,000 cap is then the most recently updated.
    query = f"repo:{slug} is:pr is:merged merged:>={since} sort:updated-desc"
    by_base: dict[str, int] = {}
    cursor = None
    scanned = 0
    total = 0
    while scanned < SEARCH_CAP:
        data = _graphql(_MERGED_SEARCH, {"q": query, "cursor": cursor}, cwd=cwd, runner=runner)
        search = data.get("search")
        if not isinstance(search, dict):
            raise GitHubError("gh api graphql search returned no object")
        try:
            total = int(search.get("issueCount") or 0)
        except (TypeError, ValueError) as exc:
            raise GitHubError(
                f"gh api graphql search returned an unreadable issueCount: "
                f"{search.get('issueCount')!r}"
            ) from exc
        nodes = search.get("nodes") or []
        if not isinstance(nodes, list):
            raise GitHubError("gh api graphql search returned no nodes")
        if not nodes:
            break
        for node in nodes:
            if scanned >= SEARCH_CAP:
                break
            scanned += 1
            # baseRefName survives deletion. Count only refs that still exist, before
            # limiting the list, so deleted branches can't displace a live candidate.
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
    return MergeCensus(
        counts=_listed(by_base, default_branch),
        capped=total > SEARCH_CAP,
        scanned=scanned,
    )


def branch_exists(target: str, name: str, *, cwd=None, runner=None) -> bool:
    """Whether `name` is a branch on `target` right now. A missing branch is False.

    Any other GitHub failure raises GitHubError: "could not check" is not "no such branch".
    """
    slug = github_slug(normalize_repo(target, field="target repository"))
    if not slug or not str(name).strip():
        return False
    ref = quote(str(name).strip(), safe="")
    try:
        _gh(["api", f"repos/{slug}/branches/{ref}", "--jq", ".name"], cwd=cwd, runner=runner)
    except GitHubError as exc:
        text = str(exc).lower()
        if "not found" in text or "404" in text:
            return False
        raise
    return True


def sort_branches(counts: list[BranchCount]) -> list[BranchCount]:
    """Busiest first; on a tie the default branch wins, then the branch name."""
    return sorted(counts, key=lambda b: (-b.merged, not b.is_default, b.name))


def pick_suggested(counts: list[BranchCount]) -> BranchCount | None:
    """The busiest branch, preferring the default branch on a tie."""
    ordered = sort_branches(list(counts))
    return ordered[0] if ordered else None


def suggestion_note(branch: BranchCount | None, default_branch: str) -> str:
    """Whether the suggestion is the default branch, said plainly when it is not."""
    if branch is None:
        return "no target branch could be suggested"
    if not default_branch:
        return "the target's default branch could not be read"
    if branch.name != default_branch:
        return f"not the default branch ({default_branch})"
    return "the default branch"


def branch_lines(counts: list[BranchCount], suggested: BranchCount | None) -> list[str]:
    """One row per target branch: the branch, its 30-day merge count and the suggestion."""
    rows = []
    for branch in sort_branches(list(counts)):
        mark = "  (suggested)" if suggested is not None and branch.name == suggested.name else ""
        rows.append(f"{branch.name}  {branch.merged}{mark}")
    return rows


def set_command(method: str, *, target: str | None = None, branch: str | None = None,
                project: str = "", server: str = "") -> str:
    """The `gban contribution set` command that would store this choice."""
    words = ["gban"]
    if server:
        words += ["--server", server]
    if project:
        words += ["--project", project]
    words += ["contribution", "set", method]
    if method in TARGETED_METHODS:
        if target:
            words += ["--target", target]
        if branch:
            words += ["--branch", branch]
    return shlex.join(words)


def terminal() -> bool:
    """True when stdin and stdout are both a terminal, so a person can answer and read."""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def compare_branches(origin: str, branch: str, target: str, target_branch: str, *,
                     cwd=None, runner=None) -> dict:
    """How far apart `origin`'s `branch` and `target`'s `target_branch` are on GitHub."""
    target_slug = github_slug(target)
    origin_slug = github_slug(origin)
    if not target_slug or not origin_slug:
        raise GitHubError("both repositories must be on github.com to compare them")
    head = branch if origin_slug == target_slug else f"{origin_slug.split('/')[0]}:{branch}"
    base_ref = quote(target_branch, safe="/")
    head_ref = quote(head, safe="/:")
    raw = _gh(
        ["api", f"repos/{target_slug}/compare/{base_ref}...{head_ref}"],
        cwd=cwd, runner=runner,
    )
    try:
        data = json.loads(raw or "{}")
    except ValueError as exc:
        raise GitHubError(f"gh api compare returned unreadable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise GitHubError("gh api compare returned no object")
    return {
        "ahead_by": int(data.get("ahead_by") or 0),
        "behind_by": int(data.get("behind_by") or 0),
        "status": str(data.get("status") or ""),
    }


def _gitops_base(client, project: str) -> str | None:
    """The project's gitops base branch, or None when that field is unset.

    A refused or unreadable reply raises Refused or GitHubError's neighbour: the caller
    reports unknown. Unset is a null value, which is not the same as a failed read.
    """
    view = client.call("GET", f"/api/projects/{project}/gitops")
    if not isinstance(view, dict):
        raise GitHubError("gitops reply was not an object")
    fields = view.get("fields")
    base = fields.get("base_branch") if isinstance(fields, dict) else None
    if not isinstance(base, dict):
        return None
    value = base.get("value")
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def integration_branch(client, project: str, origin: str, *, cwd=None,
                       runner=None) -> tuple[str, str, str]:
    """The branch show compares: gitops base branch, else the origin's default branch.

    Returns `(branch, source, error)`. `source` is `gitops` or `default`. A non-empty
    `error` means the branch could not be resolved; `branch` is then empty. The checkout's
    current branch is not an answer: distance would change with every checkout.
    """
    try:
        base = _gitops_base(client, project)
    except Refused as exc:
        return "", "", f"could not read the gitops base branch: {exc.detail}"
    except GitHubError as exc:
        return "", "", f"could not read the gitops base branch: {exc}"
    if base:
        return base, "gitops", ""
    slug = github_slug(origin)
    if not slug:
        return "", "", ("gitops base branch is unset and the repository is not on github.com")
    try:
        default = _gh(
            ["api", f"repos/{slug}", "--jq", ".default_branch"], cwd=cwd, runner=runner,
        ).strip()
    except GitHubError as exc:
        return "", "", (
            "gitops base branch is unset and the repository default branch could not be "
            f"read: {exc}"
        )
    if not default:
        return "", "", "gitops base branch is unset and GitHub named no default branch"
    return default, "default", ""


def _integration_label(branch: str, source: str) -> str:
    if source == "gitops":
        return f"integration branch {branch} (gitops base branch)"
    return f"integration branch {branch} (repository default branch)"


def last_look_text(look: dict | None) -> str:
    """What the watcher's last look said (GRPH-3720): commits behind, conflict and time.

    No look yet says so. A failed look names its time and fixed reason and never a
    commits-behind number (unknown is not zero).
    """
    if not isinstance(look, dict):
        return "no look at the target yet"
    looked_at = str(look.get("looked_at") or "")
    if look.get("failed"):
        reason = str(look.get("reason") or "").strip()
        tail = f" ({reason})" if reason else ""
        return f"failed at {looked_at}{tail}; commits behind unknown"
    behind = look.get("behind")
    conflict = look.get("conflict")
    if conflict is True:
        count = look.get("conflict_count")
        merge = f"update would conflict in {count} file{'s' if count != 1 else ''}"
    elif conflict is False:
        merge = "update would merge cleanly"
    else:
        merge = "trial merge not checked"
    return f"{behind} commits behind, {merge}; looked at {looked_at}"


def divergence(origin: str, target: str, target_branch: str, *, branch: str,
               cwd=None, runner=None) -> dict:
    """How far `branch` is from the target branch. Unknown stays unknown, never zero."""
    if not branch:
        return {"state": "unknown",
                "detail": "no integration branch to compare"}
    try:
        got = compare_branches(origin, branch, target, target_branch, cwd=cwd, runner=runner)
    except GitHubError as exc:
        return {"state": "unknown", "detail": f"could not compare on GitHub: {exc}"}
    return {"state": "compared", "branch": branch, "target_branch": target_branch, **got}


def show(client, project: str, repo: str, *, cwd=None, runner=None) -> tuple[dict, object]:
    """`gban contribution show`: the stored setting and the integration/target distance.

    The integration branch is the project's gitops base branch, or the repository's
    default branch when that is unset. `shared` keeps that branch in step with its target
    branch, so those two are compared as well. The branch checked out in this directory
    is not the distance.
    """
    query = urlencode({"repo": repo})
    reply = client.call("GET", f"/api/projects/{project}/contributions?{query}")
    rows = reply.get("contributions") if isinstance(reply, dict) else None
    rows = rows if isinstance(rows, list) else []
    setting = rows[0] if rows else {
        "repo": repo, "method": "own", "target_repo": None, "target_branch": None,
        "auto_merge": False, "never_sent_paths": [], "target_state": "unknown",
        "target_checked_at": None, "last_look": None,
    }
    method = str(setting.get("method") or "own")
    target_repo = setting.get("target_repo")
    target_branch = setting.get("target_branch")
    ccwd = cwd or Path.cwd()
    tracks = method in TARGETED_METHODS or method == "shared"
    compare_target = str(target_repo) if target_repo else (repo if method == "shared" else "")
    if tracks and compare_target and target_branch:
        branch, source, error = integration_branch(
            client, project, repo, cwd=ccwd, runner=runner)
        if error:
            distance = {"state": "unknown", "detail": error}
        else:
            distance = divergence(repo, compare_target, str(target_branch), branch=branch,
                                  cwd=ccwd, runner=runner)
            distance["branch_source"] = source
    else:
        distance = {"state": "not_applicable",
                    "detail": f"method {method!r} has no target branch to compare"}
    payload = {"project": project, "repo": repo, "setting": setting,
               "divergence": distance}
    target = (f"{target_repo} {target_branch}" if target_repo and target_branch
              else (str(target_repo) if target_repo else "none"))
    state = str(setting.get("target_state") or "unknown")
    checked = setting.get("target_checked_at")
    state_text = state + (f" (checked {checked})" if checked else "")
    if distance.get("state") == "compared":
        named = _integration_label(str(distance["branch"]),
                                   str(distance.get("branch_source") or ""))
        distance_text = (f"{distance['behind_by']} commits behind and "
                         f"{distance['ahead_by']} ahead of {compare_target} {target_branch} "
                         f"({named})")
    elif distance.get("state") == "not_applicable":
        distance_text = distance["detail"]
    else:
        distance_text = f"unknown — {distance.get('detail') or 'could not compare'}"
    never_sent = setting.get("never_sent_paths") or []
    details = [
        out_mod.Detail("Method", method),
        out_mod.Detail("Target", target),
        out_mod.Detail("Target read", state_text),
        out_mod.Detail("Divergence", distance_text),
        out_mod.Detail("Last look", last_look_text(setting.get("last_look"))),
        out_mod.Detail("Auto merge", "yes" if setting.get("auto_merge") else "no"),
    ]
    if never_sent:
        details.append(out_mod.Detail("Never sent", ", ".join(map(str, never_sent))))
    human = out_mod.Output(
        result=f"Contribution for {repo}: {method}.",
        details=details,
    )
    return payload, human


def _put(client, project: str, repo: str, *, method: str, target_repo=None,
         target_branch=None, auto_merge=None, never_sent_paths=None) -> dict:
    if method not in METHODS:
        raise ValueError(f"unknown contribution method {method!r}; methods are "
                         f"{', '.join(METHODS)}")
    normalized = normalize_repo(repo, field="repository")
    target = None
    if target_repo is not None and str(target_repo).strip():
        target = normalize_repo(str(target_repo), field="target repository")
    if method in TARGETED_METHODS:
        if not target:
            raise ValueError(f"method {method!r} needs --target")
        if target == normalized:
            raise ValueError(
                f"method {method!r} refuses a target that is the repository itself: {normalized}"
            )
    body = {
        "repo": normalized,
        "method": method,
        "target_repo": target if method in TARGETED_METHODS or method == "shared" else None,
        "target_branch": (str(target_branch).strip() or None) if target_branch else None,
        "auto_merge": method != "own" if auto_merge is None else bool(auto_merge),
        "never_sent_paths": list(never_sent_paths or []),
    }
    return client.call("PUT", f"/api/projects/{project}/contributions", body)


def _stored_row(client, project: str, repo: str) -> dict | None:
    """The stored setting for `repo`, or None when this project has no row for it.

    The list without `?repo=` returns only stored rows. `?repo=` reads a missing row as
    `own`, and a stored `own` with no other fields looks the same, so that read cannot
    say whether a person already chose.
    """
    reply = client.call("GET", f"/api/projects/{project}/contributions")
    rows = reply.get("contributions") if isinstance(reply, dict) else None
    if not isinstance(rows, list):
        return None
    try:
        want = normalize_repo(repo)
    except ValueError:
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = str(row.get("repo") or "")
        try:
            if raw and normalize_repo(raw) == want:
                return row
        except ValueError:
            continue
    return None


def _same_target(left, right) -> bool:
    if not left and not right:
        return True
    if not left or not right:
        return False
    try:
        return normalize_repo(str(left)) == normalize_repo(str(right))
    except ValueError:
        return str(left).strip() == str(right).strip()


def set_setting(client, project: str, repo: str, *, method: str, target_repo=None,
                target_branch=None, auto_merge=None, never_sent_paths=None,
                clear_never_sent: bool = False) -> tuple[dict, object]:
    """`gban contribution set`: store the setting, signed in as a person.

    A flag that was not passed keeps the stored value, and the reply says what was kept.
    `auto_merge=None` and `never_sent_paths=None` mean the flag was absent. `--no-auto-merge`
    passes False; `--clear-never-sent` passes `clear_never_sent`. A different target without
    a branch does not keep the previous target's branch.
    """
    if clear_never_sent and never_sent_paths:
        raise ValueError("pass either --never-sent or --clear-never-sent, not both")
    stored = _stored_row(client, project, repo)
    kept: list[str] = []

    if auto_merge is None and stored and stored.get("method") != "own":
        auto_merge = bool(stored.get("auto_merge"))
        kept.append("auto merge on" if auto_merge else "auto merge off")

    if clear_never_sent:
        never_sent_paths = []
    elif never_sent_paths is None:
        never_sent_paths = list(stored.get("never_sent_paths") or []) if stored else []
        if stored:
            shown = ", ".join(never_sent_paths) if never_sent_paths else "none"
            kept.append(f"never-sent paths ({shown})")

    target_absent = target_repo is None or not str(target_repo).strip()
    if target_absent and stored and method in TARGETED_METHODS and stored.get("target_repo"):
        target_repo = stored.get("target_repo")
        kept.append(f"target {target_repo}")

    if method == "shared":
        effective_target = repo
    elif method in TARGETED_METHODS:
        effective_target = target_repo
    else:
        effective_target = None
    old_target = stored.get("target_repo") if stored else None
    target_changed = not _same_target(effective_target, old_target)

    branch_absent = target_branch is None or not str(target_branch).strip()
    if branch_absent:
        if target_changed:
            target_branch = None
        elif stored and stored.get("target_branch"):
            target_branch = stored.get("target_branch")
            kept.append(f"branch {target_branch}")

    saved = _put(client, project, repo, method=method, target_repo=target_repo,
                 target_branch=target_branch, auto_merge=auto_merge,
                 never_sent_paths=never_sent_paths)
    method = str(saved.get("method") or method)
    target = saved.get("target_repo")
    branch = saved.get("target_branch")
    words = f"{method}"
    if target:
        words += f" → {target}" + (f" {branch}" if branch else "")
    details = [
        out_mod.Detail("Project", project),
        out_mod.Detail("Method", method),
        out_mod.Detail("Target", f"{target} {branch}" if target and branch
                       else (str(target) if target else "none")),
        out_mod.Detail("Auto merge", "yes" if saved.get("auto_merge") else "no"),
    ]
    if saved.get("never_sent_paths"):
        details.append(out_mod.Detail(
            "Never sent", ", ".join(map(str, saved.get("never_sent_paths")))))
    if kept:
        details.append(out_mod.Detail("Kept", "; ".join(kept)))
    human = out_mod.Output(
        result=f"Contribution for {saved.get('repo') or repo} set to {words}.",
        details=details,
    )
    return saved, human


class _Cancelled(Exception):
    """The person ended input at a prompt (Ctrl-C or EOF): store nothing, not the defaults."""


def _ask(ask, question: str) -> str:
    out_mod.ask(question)
    reader = input if ask is None else ask
    try:
        return reader("")
    except (EOFError, KeyboardInterrupt) as exc:
        out_mod.progress("")
        raise _Cancelled() from exc


def _choose_method(ask) -> str:
    prompt = ("How does this fork contribute to the target? fork / follow / own [fork]: ")
    while True:
        answer = _ask(ask, prompt).strip().lower()
        if not answer:
            answer = "fork"
        if answer in ("fork", "follow", "own"):
            return answer
        out_mod.progress(f"{answer!r} is not one of fork, follow or own")


def _choose_branch(ask, counts: list[BranchCount], suggested: BranchCount | None,
                   target: str, *, cwd=None, runner=None) -> str:
    """A listed branch, or a typed one that exists on the target but was not listed."""
    listed = {b.name for b in counts}
    default = suggested.name if suggested is not None else ""
    prompt = f"Target branch on {target}" + (f" [{default}]: " if default else ": ")
    while True:
        answer = _ask(ask, prompt).strip()
        if not answer:
            answer = default
        if not answer:
            out_mod.progress("name the target branch to use")
            continue
        if answer in listed:
            return answer
        try:
            exists = branch_exists(target, answer, cwd=cwd, runner=runner)
        except GitHubError as exc:
            out_mod.progress(f"could not check {answer} on {target}: {exc}")
            continue
        if exists:
            return answer
        shown = ", ".join(b.name for b in sort_branches(counts)) if counts else "none listed"
        out_mod.progress(
            f"{answer} is not a branch of {target}. Listed: {shown}. "
            "Type another branch that exists on the target.")


def setup_step(client, project: str, repo: Path | str, *, url: str = "",
               interactive: bool | None = None, runner=None, ask=None) -> list[dict]:
    """The contribution part of `gban setup`, as check lines for the setup report.

    A setting already stored for this origin is reported as a pass, with no question and
    no merge count: `gban contribution set` is how it changes. Otherwise, not on a
    terminal: stores nothing and prints the command that would. On a terminal: lists the
    original and its branches, offers fork/follow/own, and stores the choice as a person.
    """
    try:
        origin = origin_address(repo, runner=runner)
    except GitHubError as exc:
        # A checkout with no `git` on PATH is not "not a fork". Setup still finishes.
        return [_line("config", UNKNOWN, "contribution",
                      f"could not read origin: {exc}")]
    if origin:
        try:
            stored = _stored_row(client, project, origin)
        except Refused as exc:
            return [_line("config", UNKNOWN, "contribution",
                          f"could not read the stored contribution setting: {exc.detail}")]
        if stored is not None:
            got = str(stored.get("method") or "own")
            return [_line(
                "config", PASS, "contribution",
                f"contribution for {origin} is already {got}; gban contribution set changes it",
            )]
    try:
        fork = detect_fork(repo, runner=runner)
    except GitHubError as exc:
        return [_line("config", UNKNOWN, "contribution",
                      f"could not ask GitHub whether origin is a fork: {exc}")]
    if fork is None:
        return []
    try:
        census = branch_merge_counts(fork.parent, default_branch=fork.default_branch,
                                     cwd=repo, runner=runner)
    except GitHubError as exc:
        return [_line("config", UNKNOWN, "contribution",
                      f"origin {fork.origin} is a fork of {fork.parent}, but its branches "
                      f"could not be listed: {exc}")]
    counts = census.counts
    suggested = pick_suggested(counts)
    listing = branch_lines(counts, suggested)
    note = suggestion_note(suggested, fork.default_branch)
    cap = cap_sentence(census)
    branch_name = suggested.name if suggested is not None else None
    would = set_command("fork", target=fork.parent, branch=branch_name,
                        project=project, server=url)
    if interactive is None:
        interactive = terminal()
    if not interactive:
        rows = "; ".join(listing) if listing else "none listed"
        suggest = (f"suggested {suggested.name} ({note})" if suggested is not None
                   else note)
        limited = f" {cap}." if cap else ""
        return [_line(
            "config", UNKNOWN, "contribution",
            f"origin {fork.origin} is a fork of {fork.parent}. Branches by PRs merged in the "
            f"last {MERGE_WINDOW_DAYS} days: {rows}. {suggest}.{limited} No terminal, so nothing was "
            f"stored; run `{would}`",
        )]
    out_mod.progress(f"{fork.origin} is a fork of {fork.parent}. Target branches by PRs "
                     f"merged in the last {MERGE_WINDOW_DAYS} days:")
    for row in listing:
        out_mod.progress(f"       {row}")
    if cap:
        out_mod.progress(cap[0].upper() + cap[1:] + ".")
    if suggested is not None:
        out_mod.progress(f"Suggested: {suggested.name} ({note})")
    try:
        method = _choose_method(ask)
        branch = None
        if method in TARGETED_METHODS:
            branch = _choose_branch(ask, counts, suggested, fork.parent, cwd=repo, runner=runner)
    except _Cancelled:
        return [_line("config", UNKNOWN, "contribution",
                      f"nothing stored for {fork.origin}; run `{would}`")]
    try:
        saved = _put(client, project, fork.origin, method=method,
                     target_repo=fork.parent if method in TARGETED_METHODS else None,
                     target_branch=branch if method in TARGETED_METHODS else None)
    except ValueError as exc:
        return [_line("config", FAIL, "contribution", str(exc))]
    except Refused as exc:
        return [_line("config", FAIL, "contribution",
                      f"could not store the contribution setting: {exc.detail}"
                      + (f" — {exc.hint}" if exc.hint else ""))]
    got = str(saved.get("method") or method)
    target = saved.get("target_repo") or fork.parent
    got_branch = saved.get("target_branch") or branch
    where = f" → {target} {got_branch or ''}".rstrip() if got != "own" else ""
    return [_line("config", PASS, "contribution",
                  f"origin {fork.origin} is a fork of {fork.parent}; stored {got}{where}")]
