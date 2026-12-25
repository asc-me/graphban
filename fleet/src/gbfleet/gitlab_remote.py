"""GitLab MRs (merge request) with the installation holder's token (GRPH-2862, P136 "GitLab").

A repository whose remote is on `gitlab.com` — or on another GitLab host: one a person named
on an installation, which the box's grant names (`base_url`), or one listed in
`GBFLEET_GITLAB_HOSTS` — is never handed to `gh`. `gbfleet` opens, updates and merges its
MR through GitLab's own CLI (`glab api`, as `gh` is GitHub's) with the token the box gives on the drain credential
(`POST /api/fleet/gitlab-token`): the holder's project access token, minted by this box when
it holds the service account's token, pulled from the org — expiring within the hour — when
the org does. The box caches it until `expires_at`; this host keeps the grant in memory only
and asks again inside `REFRESH_MARGIN` of the expiry.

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

REFRESH_MARGIN = timedelta(minutes=5)
RETRY_AFTER = timedelta(seconds=60)
TIMEOUT = 60.0
MERGE_METHODS = ("merge", "squash", "rebase")

_URL = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://(?:[^@/]*@)?(?P<h1>[^/:]+)(?::\d*)?/|(?:[^@/]*@)?(?P<h2>[^/:]+):)"
    r"(?P<path>.+?)(?:\.git)?/?$", re.IGNORECASE)
_MR_URL = re.compile(r"/-/merge_requests/(\d+)")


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
            return (f"GitLab identity: {grant.identity} — the holder's token from the box for "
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
        return _Answer(status=done.returncode, body=body,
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


def merge(repo: Path, item_id: str, selector: str, *, reviewed: str, green: set[str],
          method: str = "squash", branch: str = ""):
    """Merge the item's merge request when its head is the reviewed commit and CI attested
    `suite_green` on it; pinned to that head (`sha`), so a push in between is refused by
    GitLab. Returns `propose.Merged`. Never raises; never calls `gh`."""
    from .propose import Merged
    grant, path, why = _ready(repo, branch, "")
    if grant is None:
        return Merged(item=item_id, selector=selector, skipped=True, reason=why)
    match = _MR_URL.search(selector or "")
    if match or (selector or "").lstrip("!").isdigit():
        iid = match.group(1) if match else selector.lstrip("!")
        got = _call(grant, "GET", f"{_project(path)}/merge_requests/{iid}")
        mr, problem = (got.body if isinstance(got.body, dict) else None), got.problem
    else:
        mr, problem = find_merge_request(grant, path, branch or selector)
    if problem or mr is None:
        return Merged(item=item_id, selector=selector, skipped=True,
                      reason=f"no open merge request for {branch or selector}"
                             + (f": {problem}" if problem else ""))
    url, iid = str(mr.get("web_url") or ""), mr.get("iid")
    head = str(mr.get("sha") or "")
    if str(mr.get("state") or "") == "merged":
        commit = str(mr.get("merge_commit_sha") or mr.get("squash_commit_sha") or "")
        return Merged(item=item_id, selector=selector, url=url, commit=commit, ok=bool(commit),
                      checked=("merged",), reason="" if commit else "merged, no merge commit")
    if not reviewed or not head.startswith(reviewed[:7]) or not reviewed.startswith(head[:7]):
        return Merged(item=item_id, selector=selector, url=url, checked=("reviewed",),
                      reason=f"merge request !{iid} head {head[:12] or '?'} is not the "
                             f"reviewed commit {reviewed[:12] or '?'}")
    if not any(g and (g.startswith(head[:12]) or head.startswith(g)) for g in green):
        return Merged(item=item_id, selector=selector, url=url, checked=("reviewed", "green"),
                      reason=f"no suite_green on {head[:12]}")
    if str(mr.get("title") or "").startswith("Draft:") or mr.get("draft") is True:
        undraft = _call(grant, "PUT", f"{_project(path)}/merge_requests/{iid}",
                        json_body={"title": str(mr.get("title"))[len("Draft:"):].strip()})
        if undraft.problem:
            return Merged(item=item_id, selector=selector, url=url,
                          reason=f"could not mark !{iid} ready: {undraft.problem}")
    got = _call(grant, "PUT", f"{_project(path)}/merge_requests/{iid}/merge",
                json_body={"sha": head, "squash": method == "squash",
                           "should_remove_source_branch": False})
    if got.problem or not isinstance(got.body, dict):
        return Merged(item=item_id, selector=selector, url=url,
                      checked=("reviewed", "green"),
                      reason=f"GitLab did not merge !{iid}: {got.problem or 'no answer body'}")
    commit = str(got.body.get("merge_commit_sha") or got.body.get("squash_commit_sha") or "")
    return Merged(item=item_id, selector=selector, url=url, commit=commit, ok=bool(commit),
                  checked=("reviewed", "green", "merged"),
                  reason="" if commit else "GitLab answered without a merge commit")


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
