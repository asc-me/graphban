"""Contribution methods from a checkout (GRPH-3558, P170).

`gban setup` asks GitHub whether the checkout's `origin` is a fork. When it is, setup names
the original repository, lists the target's branches by how many pull requests were merged
into each in the last 30 days, and suggests the busiest one. On a terminal it offers `fork`,
`follow` and `own` and stores the choice through the projects contribution route, signed in
as the person. Without a terminal it stores nothing and prints the command that would.

`gban contribution show` prints the stored setting and how far the fork and the target branch
are apart on GitHub. `gban contribution set` changes the setting as a signed-in person.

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


def branch_merge_counts(target: str, *, default_branch: str = "",
                        days: int = MERGE_WINDOW_DAYS, now: datetime | None = None,
                        cwd=None, runner=None) -> list[BranchCount]:
    """The target's branches, each with PRs merged into it in the last `days` days.

    Sorted busiest first; a tie puts the default branch before the rest, then by name. A
    GitHub call that fails raises GitHubError rather than reporting zero merges.
    """
    slug = github_slug(normalize_repo(target, field="target repository"))
    if not slug:
        raise GitHubError(f"{target} is not a github.com repository")
    if not default_branch:
        default_branch = _gh(["api", f"repos/{slug}", "--jq", ".default_branch"],
                             cwd=cwd, runner=runner).strip()
    names_out = _gh(
        ["api", "--paginate", f"repos/{slug}/branches", "--jq", ".[].name"],
        cwd=cwd, runner=runner,
    )
    names = [line.strip() for line in names_out.splitlines() if line.strip()]
    at = now or datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    since = (at - timedelta(days=days)).astimezone(timezone.utc).date().isoformat()
    counts: list[BranchCount] = []
    for name in names:
        query = (f"repo:{slug} is:pr is:merged base:{name} merged:>={since}")
        raw = _gh(
            ["api", "--method", "GET", "search/issues", "-f", f"q={query}",
             "--jq", ".total_count"],
            cwd=cwd, runner=runner,
        )
        try:
            merged = int(raw.strip() or "0")
        except ValueError as exc:
            raise GitHubError(
                f"gh api search/issues returned unreadable count for {name}: {raw!r}"
            ) from exc
        counts.append(BranchCount(name=name, merged=merged, is_default=name == default_branch))
    return sort_branches(counts)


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


def divergence(origin: str, target: str, target_branch: str, *, cwd=None,
               runner=None) -> dict:
    """A displayable answer to "how far apart are the two?", with unknown kept apart."""
    branch = local_branch(cwd or Path.cwd(), runner=runner)
    if not branch:
        return {"state": "unknown",
                "detail": "cannot tell which branch this checkout is on (detached HEAD or "
                          "not a checkout)"}
    try:
        got = compare_branches(origin, branch, target, target_branch, cwd=cwd, runner=runner)
    except GitHubError as exc:
        return {"state": "unknown", "detail": f"could not compare on GitHub: {exc}"}
    return {"state": "compared", "branch": branch, "target_branch": target_branch, **got}


def show(client, project: str, repo: str, *, cwd=None, runner=None) -> tuple[dict, object]:
    """`gban contribution show`: the stored setting and the fork/target distance."""
    query = urlencode({"repo": repo})
    reply = client.call("GET", f"/api/projects/{project}/contributions?{query}")
    rows = reply.get("contributions") if isinstance(reply, dict) else None
    rows = rows if isinstance(rows, list) else []
    setting = rows[0] if rows else {
        "repo": repo, "method": "own", "target_repo": None, "target_branch": None,
        "auto_merge": False, "never_sent_paths": [], "target_state": "unknown",
        "target_checked_at": None,
    }
    method = str(setting.get("method") or "own")
    target_repo = setting.get("target_repo")
    target_branch = setting.get("target_branch")
    ccwd = cwd or Path.cwd()
    if method in TARGETED_METHODS and target_repo and target_branch:
        distance = divergence(repo, str(target_repo), str(target_branch),
                              cwd=ccwd, runner=runner)
    else:
        distance = {"state": "not_applicable",
                    "detail": f"method {method!r} has no separate target branch to compare"}
    payload = {"project": project, "repo": repo, "setting": setting,
               "divergence": distance}
    target = (f"{target_repo} {target_branch}" if target_repo and target_branch
              else (str(target_repo) if target_repo else "none"))
    state = str(setting.get("target_state") or "unknown")
    checked = setting.get("target_checked_at")
    state_text = state + (f" (checked {checked})" if checked else "")
    if distance.get("state") == "compared":
        distance_text = (f"{distance['behind_by']} commits behind and "
                         f"{distance['ahead_by']} ahead of {target_repo} {target_branch} "
                         f"({distance['branch']})")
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
         target_branch=None, auto_merge=False, never_sent_paths=None) -> dict:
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
        "auto_merge": bool(auto_merge),
        "never_sent_paths": list(never_sent_paths or []),
    }
    return client.call("PUT", f"/api/projects/{project}/contributions", body)


def set_setting(client, project: str, repo: str, *, method: str, target_repo=None,
                target_branch=None, auto_merge=False, never_sent_paths=None) -> tuple[dict, object]:
    """`gban contribution set`: store the setting, signed in as a person."""
    saved = _put(client, project, repo, method=method, target_repo=target_repo,
                 target_branch=target_branch, auto_merge=auto_merge,
                 never_sent_paths=never_sent_paths)
    method = str(saved.get("method") or method)
    target = saved.get("target_repo")
    branch = saved.get("target_branch")
    words = f"{method}"
    if target:
        words += f" → {target}" + (f" {branch}" if branch else "")
    human = out_mod.Output(
        result=f"Contribution for {saved.get('repo') or repo} set to {words}.",
        details=[
            out_mod.Detail("Project", project),
            out_mod.Detail("Method", method),
            out_mod.Detail("Target", f"{target} {branch}" if target and branch
                           else (str(target) if target else "none")),
            out_mod.Detail("Auto merge", "yes" if saved.get("auto_merge") else "no"),
        ] + ([out_mod.Detail("Never sent", ", ".join(map(str, saved.get("never_sent_paths"))))]
             if saved.get("never_sent_paths") else []),
    )
    return saved, human


def _ask(ask, question: str) -> str:
    out_mod.ask(question)
    reader = input if ask is None else ask
    try:
        return reader("")
    except (EOFError, KeyboardInterrupt):
        out_mod.progress("")
        return ""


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
                   target: str) -> str:
    names = {b.name for b in counts}
    default = suggested.name if suggested is not None else ""
    prompt = f"Target branch on {target}" + (f" [{default}]: " if default else ": ")
    while True:
        answer = _ask(ask, prompt).strip()
        if not answer:
            answer = default
        if answer and (not names or answer in names):
            return answer
        if names:
            out_mod.progress(f"{answer or 'no branch'} is not a branch of {target}; choose: "
                             + ", ".join(b.name for b in sort_branches(counts)))
        else:
            out_mod.progress("name the target branch to use")


def setup_step(client, project: str, repo: Path | str, *, url: str = "",
               interactive: bool | None = None, runner=None, ask=None) -> list[dict]:
    """The contribution part of `gban setup`, as check lines for the setup report.

    Not on a terminal: stores nothing and prints the command that would. On a terminal: lists
    the original and its branches, offers fork/follow/own, and stores the choice as a person.
    """
    try:
        fork = detect_fork(repo, runner=runner)
    except GitHubError as exc:
        return [_line("config", UNKNOWN, "contribution",
                      f"could not ask GitHub whether origin is a fork: {exc}")]
    if fork is None:
        return []
    try:
        counts = branch_merge_counts(fork.parent, default_branch=fork.default_branch,
                                     cwd=repo, runner=runner)
    except GitHubError as exc:
        return [_line("config", UNKNOWN, "contribution",
                      f"origin {fork.origin} is a fork of {fork.parent}, but its branches "
                      f"could not be listed: {exc}")]
    suggested = pick_suggested(counts)
    listing = branch_lines(counts, suggested)
    note = suggestion_note(suggested, fork.default_branch)
    branch_name = suggested.name if suggested is not None else None
    would = set_command("fork", target=fork.parent, branch=branch_name,
                        project=project, server=url)
    if interactive is None:
        interactive = terminal()
    if not interactive:
        rows = "; ".join(listing) if listing else "none listed"
        suggest = (f"suggested {suggested.name} ({note})" if suggested is not None
                   else note)
        return [_line(
            "config", UNKNOWN, "contribution",
            f"origin {fork.origin} is a fork of {fork.parent}. Branches by PRs merged in the "
            f"last {MERGE_WINDOW_DAYS} days: {rows}. {suggest}. No terminal, so nothing was "
            f"stored; run `{would}`",
        )]
    out_mod.progress(f"{fork.origin} is a fork of {fork.parent}. Target branches by PRs "
                     f"merged in the last {MERGE_WINDOW_DAYS} days:")
    for row in listing:
        out_mod.progress(f"       {row}")
    if suggested is not None:
        out_mod.progress(f"Suggested: {suggested.name} ({note})")
    method = _choose_method(ask)
    if method not in ("fork", "follow", "own"):
        return [_line("config", UNKNOWN, "contribution",
                      f"nothing stored for {fork.origin}; run `{would}`")]
    branch = None
    if method in TARGETED_METHODS:
        branch = _choose_branch(ask, counts, suggested, fork.parent)
        if not branch:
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
