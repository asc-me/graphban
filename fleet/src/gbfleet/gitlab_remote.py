"""GitLab MRs (merge request) with the installation holder's token (GRPH-2862, P136 "GitLab").

A repository whose remote is on `gitlab.com` — or on another GitLab host: one a person named
on an installation, which the box's grant names (`base_url`), or one listed in
`GBFLEET_GITLAB_HOSTS` — is never handed to `gh`. `gbfleet` opens, updates and merges its
MR through GitLab's own CLI (`glab api`, as `gh` is GitHub's) with the token the box gives on the drain credential
(`POST /api/fleet/gitlab-token`): the holder's project access token, minted by this box when
it holds the service account's token, pulled from the org — expiring within the hour — when
the org does. The box caches it until `expires_at`; this host keeps the grant in memory only
and asks again inside `REFRESH_MARGIN` of the expiry.

Merging is not decided here. `propose._merge` is the one set of merge gates for both forges;
this module only reads a merge request in the shape those gates read (`view`, `as_pr`,
`changed_files`) and carries out what they decided (`ready`, `update_branch`, `merge`,
`close`).

A missing token names the holder and the box's reason, and nothing is tried in its place: not
`gh`, not a person's login. The token rides only the calls that need it (`GITLAB_TOKEN` in
a `glab` call's environment, `GIT_CONFIG_*` for a push), is never written to disk, never logged, never posted back.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil

from .client import Graphban, ObservationRefused

GITLAB_HOST = "gitlab.com"
#: Extra GitLab hosts this host treats as GitLab before the box has named one, comma-separated.
HOSTS_ENV = "GBFLEET_GITLAB_HOSTS"
#: The stable word a refusal for a GitLab remote starts with.
GITLAB_REMOTE = "gitlab_remote"
#: No token from the holder: the box's reason follows.
TOKEN_MISSING = "gitlab_token_missing"  # nosec B105 — a refusal code, not a credential

#: GitLab was asked and did not answer something readable. Not "no merge request": the
#: merge is held and asked again, never proposed a second time or taken out of `done`.
UNREADABLE = "gitlab could not be read"
#: A merge request GitLab would not mark ready, and one it would not merge. Both are final
#: for this pass, as `gh pr ready failed` and `gh pr merge failed` are (the Merger's
#: leave-done markers name these two sentences too).
READY_FAILED = "GitLab did not mark the merge request ready"
MERGE_FAILED = "GitLab did not merge the merge request"

REFRESH_MARGIN = timedelta(minutes=5)
RETRY_AFTER = timedelta(seconds=60)
TIMEOUT = 60.0
#: Rows per page GitLab allows, and how many pages of one listing are read before the
#: listing is called unreadable — a listing cut short must never read as the whole of it.
PAGE = 100
MAX_PAGES = 50

_URL = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://(?:[^@/]*@)?(?P<h1>[^/:]+)(?::\d*)?/|(?:[^@/]*@)?(?P<h2>[^/:]+):)"
    r"(?P<path>.+?)(?:\.git)?/?$", re.IGNORECASE)
_MR_URL = re.compile(r"/-/merge_requests/(\d+)")
#: The title prefixes GitLab reads as "draft".
_DRAFT = re.compile(r"^\s*(?:\[draft\]|draft:|\(draft\))\s*", re.IGNORECASE)


def wall_now() -> datetime:
    """The clock a grant's expiry is compared to. Tests replace this."""
    return datetime.now(timezone.utc)


def parse_remote(url: str) -> tuple[str, str] | None:
    """`(host, group/…/project)` of a remote URL, lowercased host; None when unreadable."""
    match = _URL.match((url or "").strip())
    if match is None:
        return None
    host = (match.group("h1") or match.group("h2") or "").lower()
    path = match.group("path").strip("/")
    return (host, path) if host and "/" in path else None


@dataclass(frozen=True)
class GitlabGrant:
    """One token the box handed this host: in memory only."""

    token: str
    expires_at: datetime
    repository: str
    base_url: str
    identity: str
    holder: str

    def __repr__(self) -> str:  # the token is never in a repr
        return (f"GitlabGrant(repository={self.repository!r}, base_url={self.base_url!r}, "
                f"holder={self.holder!r}, expires_at={self.expires_at.isoformat()})")


class GitlabToken:
    """This host's GitLab grant and the refusal when there is none. Process state: `until`
    binds it once per run, every GitLab call consults it, tests reset it."""

    def __init__(self) -> None:
        self.bind(None, agent_id="")

    def bind(self, client: Graphban | None, *, agent_id: str, drain: str = "",
             scope: str = "", host: str = "", host_id: str | None = None) -> None:
        self.client, self.agent_id = client, agent_id
        self.drain, self.scope, self.host, self.host_id = drain, scope, host, host_id
        self.grant: GitlabGrant | None = None
        self.refusal = ""
        self.asked = False
        self._next_ask_at: datetime | None = None
        #: Hosts the box named as GitLab in a grant (a self-hosted one included).
        self.named_hosts: set[str] = set()

    def _cannot_ask(self) -> str:
        if self.client is None:
            return "no box connection to ask for the holder's GitLab token"
        if not self.agent_id:
            return "this run has no registered agent to ask as"
        if not (self.drain or self.scope):
            return "this run names no drain or scope to ask the box for a GitLab token"
        if not self.host:
            return "this host did not declare a hostname"
        return ""

    def current(self, now: datetime | None = None) -> GitlabGrant | None:
        """The grant to act with, asking the box when the cached one is spent or absent."""
        now = now or wall_now()
        if self.grant is not None and self.grant.expires_at > now + REFRESH_MARGIN:
            return self.grant
        alive = self.grant if self.grant is not None and self.grant.expires_at > now else None
        why = self._cannot_ask()
        if why:
            self.refusal = self.refusal or why
            return alive
        if self._next_ask_at is not None and now < self._next_ask_at:
            return alive
        self.asked = True
        ask = getattr(self.client, "post_gitlab_token", None)
        if not callable(ask):
            self.refusal = "this client cannot ask the box for a GitLab token"
            self._next_ask_at = now + RETRY_AFTER
            return alive
        try:
            got = ask(agent_id=self.agent_id, drain=self.drain, scope=self.scope,
                      host=self.host, host_id=self.host_id)
        except ObservationRefused as exc:
            self.refusal = _refusal_text(exc)
            self._next_ask_at = now + RETRY_AFTER
            return alive
        token = str(got.get("token") or "")
        expires = _parse_expiry(got.get("expires_at"))
        base_url = str(got.get("base_url") or f"https://{GITLAB_HOST}").rstrip("/")
        if not token or expires is None:
            self.refusal = "the box's answer carried no GitLab token or expiry"
            self._next_ask_at = now + RETRY_AFTER
            return alive
        self.grant = GitlabGrant(
            token=token, expires_at=expires, repository=str(got.get("repository") or ""),
            base_url=base_url, identity=str(got.get("identity") or "gitlab"),
            holder=str(got.get("holder") or ""))
        self.named_hosts.add(base_url.split("://", 1)[-1].split("/", 1)[0].lower())
        self.refusal, self._next_ask_at = "", None
        return self.grant

    def hosts(self) -> set[str]:
        extra = {h.strip().lower() for h in os.environ.get(HOSTS_ENV, "").split(",")
                 if h.strip()}
        return {GITLAB_HOST, *extra, *self.named_hosts}

    def start_line(self, now: datetime | None = None) -> str:
        grant = self.current(now)
        if grant is not None:
            holder = _holder_words(grant.holder)
            return (f"GitLab identity: {grant.identity} — connector gitlab, holder {holder}: "
                    f"the holder's token from the box for "
                    f"{grant.repository}, expires "
                    f"{grant.expires_at.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}")
        return f"GitLab identity: none — {self.refusal or self._cannot_ask() or 'not asked'}"


def _refusal_text(exc: ObservationRefused) -> str:
    """The box's own refusal when it answered 422 (it names the holder and its reason); the
    failure to ask otherwise — never the one read as the other."""
    if exc.status == 422:
        body = (exc.body or "").strip()
        try:
            detail = json.loads(body).get("detail")
            if isinstance(detail, str) and detail.strip():
                return detail.strip()
        except (ValueError, AttributeError):
            pass
        return f"the box refused a GitLab token: {body[:200]}"
    return f"could not ask the box for a GitLab token: {exc}"


def _parse_expiry(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


_token = GitlabToken()


def bind(client: Graphban | None, *, agent_id: str, drain: str = "", scope: str = "",
         host: str = "", host_id: str | None = None) -> None:
    _token.bind(client, agent_id=agent_id, drain=drain, scope=scope, host=host,
                host_id=host_id)


def current(now: datetime | None = None) -> GitlabGrant | None:
    return _token.current(now)


def start_line(now: datetime | None = None) -> str:
    return _token.start_line(now)


def reset() -> None:
    _token.bind(None, agent_id="")


# ---- which repositories are GitLab's ----------------------------------------------------------


def remote(repo: Path) -> tuple[str, str] | None:
    """`(host, project path)` when `repo`'s `origin` is on a GitLab host, else None."""
    from .propose import remote_url
    parsed = parse_remote(remote_url(repo))
    if parsed is None or parsed[0] not in _token.hosts():
        return None
    return parsed


def refusal(repo: Path) -> subprocess.CompletedProcess | None:
    """A failed answer, made without running `gh`, when `repo` is a GitLab repository: `gh`
    is GitHub's client and is never the one for it. None for any other remote."""
    found = remote(repo)
    if found is None:
        return None
    return subprocess.CompletedProcess(
        ["gh"], 1, "",
        f"{GITLAB_REMOTE}: this repository's remote is on {found[0]} (GitLab); gbfleet uses "
        "the GitLab connector with the installation holder's token, so gh was not called\n")


def missing(repo_path: str) -> str:
    """Why there is no token, naming the holder (the box's refusal does) — and that `gh` was
    not tried in its place."""
    why = _token.refusal or _token._cannot_ask() or "the box gave no token"
    return f"{TOKEN_MISSING}: no GitLab token for {repo_path}: {why}; gh was not tried"


# ---- the API -------------------------------------------------------------------------------


@dataclass
class _Answer:
    status: int = 0
    body: object = None
    problem: str = ""
    #: What GitLab (or `glab`) said on a refusal, without the endpoint this asked for.
    said: str = ""

    @property
    def not_found(self) -> bool:
        """GitLab answered 404. Read from its words only: the endpoint can hold a `404`
        of its own (merge request !404)."""
        return bool(self.problem) and bool(re.search(r"\b404\b", self.said))


def find() -> str:
    """`glab`, GitLab's own CLI: the client for a GitLab remote, as `gh` is for GitHub."""
    return shutil.which("glab") or ""


def _call(grant: GitlabGrant, method: str, path: str, *, params: dict | None = None,
          json_body: dict | None = None) -> _Answer:
    """One GitLab API call through `glab api`, acting as the holder's token (`GITLAB_TOKEN`
    in the call's environment only). `path` is the v4 endpoint without `/api/v4`."""
    glab = find()
    if not glab:
        return _Answer(problem="glab (GitLab's CLI) is not installed on this host, so the "
                               "GitLab connector could not be called; gh was not tried")
    host = grant.base_url.split("://", 1)[-1].split("/", 1)[0]
    argv = [glab, "api", "--hostname", host, "--method", method, path.lstrip("/")]
    for key, value in (params or {}).items():
        argv += ["--raw-field", f"{key}={value}"]
    stdin = None
    if json_body is not None:
        argv += ["--input", "-", "--header", "Content-Type: application/json"]
        stdin = json.dumps(json_body)
    env = {**os.environ, "GITLAB_TOKEN": grant.token, "GITLAB_HOST": host,
           "GLAB_NO_PROMPT": "1"}
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, text=True,
                              timeout=TIMEOUT, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return _Answer(problem=f"glab could not run: {type(exc).__name__}")
    text = (done.stdout or "").strip()
    try:
        body = json.loads(text) if text else None
    except ValueError:
        body = None
    if done.returncode != 0:
        said = " ".join(((done.stderr or "") + " " + text).replace(grant.token, "[removed]")
                        .split())[:300]
        return _Answer(status=done.returncode, body=body, said=said,
                       problem=f"GitLab refused {method} {path}" + (f': "{said}"' if said else ""))
    return _Answer(status=0, body=body)


def _project(path: str) -> str:
    # A GitLab project path is `[A-Za-z0-9_.-]` segments: only the slashes need encoding.
    return "projects/" + path.replace("/", "%2F")


def find_merge_request(grant: GitlabGrant, path: str, branch: str,
                       state: str = "opened") -> tuple[dict | None, str]:
    """The newest merge request from `branch` in `state`, or `(None, problem)`."""
    got = _call(grant, "GET", _project(path) + "/merge_requests",
                params={"source_branch": branch, "state": state, "order_by": "created_at",
                        "sort": "desc", "per_page": 20})
    if got.problem:
        return None, got.problem
    rows = [r for r in got.body if isinstance(r, dict)] if isinstance(got.body, list) else []
    return (rows[0] if rows else None), ""


def _ready(repo: Path, branch: str, base: str) -> tuple[GitlabGrant | None, str, str]:
    found = remote(repo)
    path = found[1] if found else ""
    grant = current()
    if grant is None:
        return None, path, missing(path or str(repo))
    if grant.repository and grant.repository.lower() != path.lower():
        return None, path, (f"{TOKEN_MISSING}: the box's GitLab token is for "
                            f"{grant.repository}, not {path}; gh was not tried")
    return grant, path, ""


def propose(repo: Path, branch: str, base: str, *, title: str, body: str):
    """Open a draft merge request for `branch` against `base`, or update the open one.

    Returns `propose.Proposed`. Never raises; never calls `gh`."""
    from .propose import Proposed
    if not base:
        return Proposed(branch=branch, skipped=True, reason="no base branch to propose against")
    grant, path, why = _ready(repo, branch, base)
    if grant is None:
        return Proposed(branch=branch, skipped=True, reason=f"nothing proposed {branch}: {why}")
    existing, problem = find_merge_request(grant, path, branch)
    if problem:
        return Proposed(branch=branch, reason=f"could not look up a merge request for "
                                              f"{branch}: {problem}")
    if existing is not None:
        iid = existing.get("iid")
        draft = str(existing.get("title") or "").startswith("Draft:")
        got = _call(grant, "PUT", f"{_project(path)}/merge_requests/{iid}",
                    json_body={"title": f"Draft: {title}" if draft else title,
                               "description": body, "target_branch": base})
        if got.problem:
            return Proposed(branch=branch, url=str(existing.get("web_url") or ""),
                            reason=f"could not update merge request !{iid}: {got.problem}")
        return Proposed(branch=branch, url=str(existing.get("web_url") or ""), ok=True,
                        reason=f"updated merge request !{iid}")
    got = _call(grant, "POST", _project(path) + "/merge_requests",
                json_body={"source_branch": branch, "target_branch": base,
                           "title": f"Draft: {title}", "description": body,
                           "remove_source_branch": False})
    if got.problem or not isinstance(got.body, dict):
        return Proposed(branch=branch, reason=f"could not open a merge request for {branch}: "
                                              f"{got.problem or 'no answer body'}")
    return Proposed(branch=branch, url=str(got.body.get("web_url") or ""), ok=True)


# ---- a merge request, read in the shape `propose._merge` gates on ------------------------------
#
# GRPH-2862 (bounce). There is ONE merge: `propose._merge`. It compares the head with the
# reviewed commit (also on a MERGED request), requires `suite_green` on it, refuses a red one,
# refuses files no sign-off covers, asks for `scans_clean` on the release ref, looks at the
# item's siblings and renumbers a stale migration. What follows is only the forge's
# side of that — read a merge request, list its files, mark it ready, rebase it, merge it
# pinned, close it — so a GitLab repository goes through the same gates as a GitHub one.

#: `detailed_merge_status` values that are a rule of the project, not a moment: the same
#: answer as GitHub's `BLOCKED` with every check finished.
_BLOCKING = frozenset({
    "ci_must_pass", "not_approved", "discussions_not_resolved", "blocked_status",
    "requested_changes", "jira_association_missing", "external_status_checks",
    "security_policy_violations", "locked_paths", "locked_lfs_files", "title_regex",
    "merge_time", "commits_status",
})
_STATES = {"opened": "OPEN", "merged": "MERGED", "closed": "CLOSED"}


def _iid(selector: str) -> str:
    """The merge request number a selector names (`…/-/merge_requests/7`, `!7`, `7`), or ""."""
    text = (selector or "").strip()
    match = _MR_URL.search(text)
    if match:
        return match.group(1)
    bare = text.lstrip("!#")
    return bare if bare.isdigit() else ""


def _mergeability(mr: dict) -> tuple[str, str, list[dict]]:
    """`(mergeable, mergeStateStatus, statusCheckRollup)` in GitHub's words.

    Anything GitLab is still working out, and any status this does not know, is UNKNOWN: a
    hold that is asked again, never a merge and never a terminal refusal."""
    detail = str(mr.get("detailed_merge_status") or "").lower()
    if not detail:
        # Before GitLab 15.6 there is only `merge_status`, which knows about conflicts alone.
        detail = {"can_be_merged": "mergeable",
                  "cannot_be_merged": "conflict"}.get(str(mr.get("merge_status") or "").lower(), "")
    if mr.get("has_conflicts") is True or detail == "conflict":
        return "CONFLICTING", "DIRTY", []
    if detail == "mergeable":
        return "MERGEABLE", "CLEAN", []
    if detail == "need_rebase":
        return "MERGEABLE", "BEHIND", []
    if detail == "ci_still_running":
        return "UNKNOWN", "BLOCKED", [{"name": "pipeline", "status": "IN_PROGRESS"}]
    if detail in _BLOCKING:
        return "UNKNOWN", "BLOCKED", []
    return "UNKNOWN", "UNKNOWN", []


def as_pr(mr: dict) -> dict:
    """A GitLab merge request under the field names `gh pr view --json` uses.

    `headRefOid` is `sha`, the head of the source branch: the commit a sign-off can cover,
    on a merged request too. `mergeCommit` is the commit that landed — the merge commit, the
    squash commit, or under a fast-forward (GitLab names neither) the head itself.
    `mergeStatusDetail` and `changesCount` are GitLab's own, kept for the reason a hold gives
    and for checking that a file listing is whole."""
    state = str(mr.get("state") or "").lower()
    head = str(mr.get("sha") or "")
    title = str(mr.get("title") or "")
    mergeable, status, rollup = _mergeability(mr)
    landed = ""
    if state == "merged":
        landed = str(mr.get("merge_commit_sha") or mr.get("squash_commit_sha") or head)
    source, target = mr.get("source_project_id"), mr.get("target_project_id")
    iid = mr.get("iid")
    return {
        "number": iid if isinstance(iid, int) and not isinstance(iid, bool) else None,
        "url": str(mr.get("web_url") or ""),
        "title": title,
        "body": str(mr.get("description") or ""),
        "state": _STATES.get(state, state.upper()),
        "isDraft": bool(mr.get("draft") is True or mr.get("work_in_progress") is True
                        or _DRAFT.match(title)),
        "mergeable": mergeable,
        "mergeStateStatus": status,
        "headRefOid": head,
        "headRefName": str(mr.get("source_branch") or ""),
        "baseRefName": str(mr.get("target_branch") or ""),
        "isCrossRepository": source is not None and target is not None and source != target,
        "mergeCommit": {"oid": landed} if landed else None,
        "statusCheckRollup": rollup,
        "mergeStatusDetail": str(mr.get("detailed_merge_status") or mr.get("merge_status") or ""),
        "changesCount": str(mr.get("changes_count") or ""),
    }


def _listing(grant: GitlabGrant, path: str, params: dict) -> tuple[list[dict], str]:
    """Every row of one merge-request listing, or `([], problem)`. A listing longer than
    `MAX_PAGES` pages is a problem, not its first pages."""
    rows: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        got = _call(grant, "GET", _project(path) + "/merge_requests",
                    params={**params, "per_page": PAGE, "page": page})
        if got.problem:
            return [], got.problem
        if not isinstance(got.body, list):
            return [], "GitLab's merge request listing was not a list"
        rows += [r for r in got.body if isinstance(r, dict)]
        if len(got.body) < PAGE:
            return rows, ""
    return [], (f"GitLab's merge request listing is longer than {MAX_PAGES * PAGE} rows; "
                "not all of it was read")


def _load(repo: Path, selector: str) -> tuple[GitlabGrant | None, str, dict | None, str]:
    """`(grant, project path, merge request, error)` for a selector: a merge request URL of
    this project, a number, or a branch (its open request, else its newest in any state).

    Three kinds of miss, told apart by how the error starts: `TOKEN_MISSING` (the holder gave
    no token), `UNREADABLE` (GitLab did not answer), and `no PR for` — GitLab answered, and
    there is none."""
    grant, path, why = _ready(repo, "", "")
    if grant is None:
        return None, path, None, why
    text = (selector or "").strip()
    iid = _iid(text)
    if text.lower().startswith(("http://", "https://")):
        if not iid or f"/{path.lower()}/-/merge_requests/" not in text.lower():
            return grant, path, None, f"no PR for {text}: not a merge request of {path}"
    elif not iid:
        rows, problem = _listing(grant, path, {"source_branch": text, "state": "all",
                                               "order_by": "created_at", "sort": "desc"})
        if problem:
            return grant, path, None, f"{UNREADABLE}: {problem}"
        rows = [r for r in rows if r.get("iid") is not None]
        if not rows:
            return grant, path, None, (f"no PR for {text}: no merge request from that branch "
                                       f"in {path}")
        opened = [r for r in rows if str(r.get("state") or "").lower() == "opened"]
        iid = str((opened or rows)[0].get("iid"))
    # Always the single read: it is the one that carries `changes_count` and has GitLab
    # work out `detailed_merge_status` afresh; a listing row is neither.
    got = _call(grant, "GET", f"{_project(path)}/merge_requests/{iid}")
    if got.not_found:
        return grant, path, None, f"no PR for {text}: no merge request !{iid} in {path}"
    if got.problem:
        return grant, path, None, f"{UNREADABLE}: {got.problem}"
    if not isinstance(got.body, dict) or got.body.get("iid") is None:
        return grant, path, None, (f"{UNREADABLE}: GitLab's answer for !{iid} was not a "
                                   "merge request")
    return grant, path, got.body, ""


def view(repo: Path, selector: str) -> tuple[dict | None, str]:
    """`propose.view` for a GitLab repository: `(merge request as a PR, error)`."""
    _grant, _path, mr, err = _load(repo, selector)
    return (as_pr(mr), "") if mr is not None else (None, err)


def existing_any(repo: Path, branch: str) -> dict:
    """The merge request for `branch` in any state — the open one first — or {}."""
    pr, _err = view(repo, branch) if (branch or "").strip() and not _iid(branch) else (None, "")
    return pr or {}


def open_requests(repo: Path) -> list[dict]:
    """Every open merge request of this project as a PR, or [] when it cannot be read."""
    grant, path, why = _ready(repo, "", "")
    if grant is None:
        return []
    rows, problem = _listing(grant, path, {"state": "opened"})
    return [] if problem else [as_pr(r) for r in rows]


def changed_files(repo: Path, selector: str) -> tuple[list[str], str]:
    """`(files, error)`: every file the merge request changes, as GitLab's own diff names
    them (the new path; the old one for a deletion).

    A listing that is not whole is an error, never a pass: GitLab stops listing past its
    diff limits and says so only in `changes_count` (`"1000+"`), so the count is compared
    with what was listed."""
    grant, path, mr, err = _load(repo, selector)
    if grant is None or mr is None:
        return [], f"could not read the merge request's changed files: {err}"
    iid = mr.get("iid")
    files: list[str] = []
    whole = False
    for page in range(1, MAX_PAGES + 1):
        got = _call(grant, "GET", f"{_project(path)}/merge_requests/{iid}/diffs",
                    params={"per_page": PAGE, "page": page})
        if got.problem or not isinstance(got.body, list):
            return [], ("could not read the merge request's changed files: "
                        + (got.problem or "GitLab's answer was not a list of diffs"))
        for row in got.body:
            name = str((row.get("new_path") or row.get("old_path") or "")
                       if isinstance(row, dict) else "").strip()
            if not name:
                return [], (f"could not read the merge request's changed files: GitLab listed "
                            f"a diff of !{iid} without a path")
            if name not in files:
                files.append(name)
        if len(got.body) < PAGE:
            whole = True
            break
    count = str(mr.get("changes_count") or "").strip()
    if not whole or count.endswith("+") or (count.isdigit() and int(count) > len(files)):
        return [], (f"could not read every changed file of !{iid}: GitLab counts "
                    f"{count or 'more'} and listed {len(files)}")
    return files, ""


def _done(got: _Answer, what: str = "") -> subprocess.CompletedProcess:
    """A GitLab call as the `CompletedProcess` `propose._merge` reads a `gh` call from."""
    if got.problem:
        return subprocess.CompletedProcess(["glab"], got.status or 1, "", got.problem + "\n")
    return subprocess.CompletedProcess(["glab"], 0, what, "")


def _failed(why: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["glab"], 1, "", why + "\n")


def ready(repo: Path, selector: str) -> subprocess.CompletedProcess:
    """Take the merge request out of draft (`gh pr ready`): its title without the prefix."""
    grant, path, mr, err = _load(repo, selector)
    if grant is None or mr is None:
        return _failed(err)
    title = str(mr.get("title") or "")
    while _DRAFT.match(title):
        title = _DRAFT.sub("", title, count=1)
    return _done(_call(grant, "PUT", f"{_project(path)}/merge_requests/{mr.get('iid')}",
                       json_body={"title": title or str(mr.get("title") or "")}))


def update_branch(repo: Path, selector: str) -> subprocess.CompletedProcess:
    """Rebase the source branch onto its target (`gh pr update-branch --rebase`). GitLab has
    no "merge the target in" call, and a request it reports `need_rebase` needs this one."""
    grant, path, mr, err = _load(repo, selector)
    if grant is None or mr is None:
        return _failed(err)
    return _done(_call(grant, "PUT",
                       f"{_project(path)}/merge_requests/{mr.get('iid')}/rebase"))


def merge(repo: Path, selector: str, *, head: str, method: str = "squash",
          ) -> subprocess.CompletedProcess:
    """Merge the request, PINNED to `head` (`sha`): a push since the gates looked makes
    GitLab refuse instead of merging a head nobody reviewed. No head, no merge."""
    if not (head or "").strip():
        return _failed("no head commit to pin the merge to")
    grant, path, mr, err = _load(repo, selector)
    if grant is None or mr is None:
        return _failed(err)
    return _done(_call(grant, "PUT", f"{_project(path)}/merge_requests/{mr.get('iid')}/merge",
                       json_body={"sha": head, "squash": method == "squash",
                                  "should_remove_source_branch": False}))


def close(repo: Path, selector: str, comment: str = "") -> subprocess.CompletedProcess:
    """Close the merge request, with `comment` as a note first (`gh pr close --comment`).
    The note is best effort; the close is the answer."""
    grant, path, mr, err = _load(repo, selector)
    if grant is None or mr is None:
        return _failed(err)
    base = f"{_project(path)}/merge_requests/{mr.get('iid')}"
    if comment:
        _call(grant, "POST", base + "/notes", json_body={"body": comment})
    return _done(_call(grant, "PUT", base, json_body={"state_event": "close"}))


def git_config(cwd: Path | str, now: datetime | None = None) -> list[tuple[str, str]] | None:
    """The `url.<token-url>.insteadOf` rewrite that pushes this checkout's GitLab remote over
    https with the holder's token, or None (no GitLab remote, no token, or a token for another
    project — a token for one project never rewrites a push to another)."""
    from .propose import remote_url
    url = remote_url(Path(cwd))
    parsed = parse_remote(url)
    if parsed is None or parsed[0] not in _token.hosts():
        return None
    grant = _token.current(now)
    if grant is None or grant.repository.lower() != parsed[1].lower():
        return None
    target = f"{grant.base_url.replace('https://', f'https://oauth2:{grant.token}@', 1)}" \
             f"/{grant.repository}.git"
    return [(f"url.{target}.insteadOf", url)]


def overlay_env(env: dict[str, str], cwd: Path | str,
                now: datetime | None = None) -> dict[str, str]:
    """`env` with the push rewrite added through `GIT_CONFIG_*` when a GitLab token is in use,
    unchanged otherwise. Nothing is written to a git config file."""
    config = git_config(cwd, now)
    if not config:
        return env
    out = dict(env)
    try:
        count = int(out.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        count = 0
    for key, value in config:
        out[f"GIT_CONFIG_KEY_{count}"] = key
        out[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    out["GIT_CONFIG_COUNT"] = str(count)
    out.setdefault("GIT_TERMINAL_PROMPT", "0")
    return out


def _holder_words(value) -> str:
    """The holder as the box named it, said as a holder (GRPH-2875): `box` is the box that
    answered, `org` the org; a deployment id is said as it came."""
    text = str(value or "").strip()[:200]
    return {"box": "the box", "org": "the org", "": "the box"}.get(text, text)
