"""Per-cycle GitHub cost, and the listings that used to be re-read in full (GRPH-2635).

`gh api rate_limit` does not spend the primary quota. A conditional GET that comes
back 304 does not either, and it costs no GraphQL points because it is not GraphQL.

The cache lives in this process, not in `gh --cache`. Dropping it is how the test
proves a second read is a full listing: `gh`'s own cache would still answer it.
"""
from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from contextlib import contextmanager
from math import ceil
from pathlib import Path

HOUR_SHARE = 0.10
PER_PAGE = 100
#: The most pages one full refresh reads. REST has no state=merged, so the merged
#: listing walks closed pulls newest-updated first until it has `limit` MERGED rows;
#: closed-unmerged drafts can crowd the front of that order, and the cap bounds what
#: one refresh costs when they do (GRPH-2635 bounce at f5b6ffaa).
MAX_PAGES = 10
MISS = object()

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_HOST = re.compile(r"^[a-z][a-z0-9+.-]*://(?:[^/@]+@)?([^/:]+)", re.IGNORECASE)

_auth: dict[str, bool | None] = {}
_listings: dict[tuple[str, str], dict] = {}
_calls: Counter[str] = Counter()
# Rate-limit reads only. Tests replace this; patching subprocess.run would also
# replace git, which `until.run` needs while it is proving the cycle log.
_RUN = subprocess.run

#: Logins refused since this process started. It only grows; `reset` leaves it alone.
_losses = 0


def reset() -> None:
    """Drop the run's auth answers, listing cache, and call counts."""
    from . import github_pulls

    _auth.clear()
    _listings.clear()
    _calls.clear()
    github_pulls.clear()


def begin_cycle() -> None:
    """A new cycle's call list. A confirmed login and listings last the whole run; a PR
    status read lasts the cycle (GRPH-2828)."""
    from . import github_pulls

    _calls.clear()
    github_pulls.clear()


def host_of(repo: Path | str) -> str:
    """The GitHub host this checkout talks to, or "" when the remote cannot be read.

    "" still caches: one process with no remote is one host.
    """
    try:
        done = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(repo), capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return _host((done.stdout or "").strip())


def _host(url: str) -> str:
    if url.startswith("git@") and ":" in url:
        return url.split("@", 1)[1].split(":", 1)[0]
    match = _HOST.match(url)
    if match:
        return match.group(1)
    return ""


def cached_auth(host: str):
    """The run's confirmed login for `host`, or `MISS`. Only True is ever stored:
    a refusal or an unread probe must be asked again (GRPH-2635 bounce at f5b6ffaa)."""
    if host not in _auth:
        return MISS
    return _auth[host]


def store_auth(host: str, value: bool | None) -> None:
    """The probe stores only a confirmed login; False and None stay uncached."""
    if value is True:
        _auth[host] = value


def auth_losses() -> int:
    """How many times this process saw a login refused (GRPH-3143). A caller that keeps a
    confirmed login across a spent budget compares it, so a login lost since is not kept."""
    return _losses


def has_auth() -> bool:
    """Whether any host's login was confirmed this run. Reads memory, runs nothing."""
    return bool(_auth)


def invalidate_auth(host: str | None = None) -> None:
    """Forget a host, or every host. The next auth check probes again."""
    global _losses
    _losses += 1
    if host is None:
        _auth.clear()
        return
    _auth.pop(host, None)


def call_kind(args) -> str:
    """A short name for one `gh` invocation. "" for the free rate-limit read."""
    argv = [str(part) for part in args]
    if argv and argv[0] == "gh":
        argv = argv[1:]
    if not argv:
        return "gh"
    if argv[0] == "api":
        blob = " ".join(argv)
        if "rate_limit" in blob and "pulls" not in blob:
            return ""
        if "pulls" in blob and "-X" not in argv and "POST" not in blob:
            if "state=closed" in blob or "state=merged" in blob:
                return "pr list merged"
            if "state=all" in blob:
                return "pr list all"
            return "pr list"
        return "api"
    if argv[0] == "auth" and len(argv) > 1 and argv[1] == "status":
        return "auth status"
    if argv[0] == "pr" and len(argv) > 1:
        verb = argv[1]
        if verb == "list":
            state = _flag(argv, "--state")
            if state in ("merged", "closed"):
                return "pr list merged"
            if state == "all":
                return "pr list all"
            return "pr list"
        if verb == "view":
            return "pr view"
        return f"pr {verb}"
    if argv[0] == "run" and len(argv) > 1 and argv[1] == "list":
        return "run list"
    return " ".join(argv[:2])


def _flag(argv: list[str], name: str) -> str:
    if name not in argv:
        return ""
    index = argv.index(name)
    if index + 1 >= len(argv):
        return ""
    return argv[index + 1]


def note_call(args) -> None:
    kind = call_kind(args)
    if kind:
        _calls[kind] += 1


def auth_failure(text: str) -> bool:
    """True when `gh` refused for want of a credential, not because the PR is missing."""
    from . import worktree

    if worktree.gh_not_authenticated(text):
        return True
    low = (text or "").lower()
    return any(mark in low for mark in (
        "bad credentials",
        "http 401",
        "requires authentication",
        "authentication required",
        "authentication failed",
    ))


def note_result(done) -> None:
    """A credential refusal forgets the cached auth answer. Any other miss does not."""
    if done is None or getattr(done, "returncode", 0) == 0:
        return
    text = f"{getattr(done, 'stderr', '') or ''}\n{getattr(done, 'stdout', '') or ''}"
    if auth_failure(text):
        invalidate_auth()


def read_rate_limit(repo: Path | str | None) -> dict | None:
    """`resources.graphql` and `resources.core` from `gh api rate_limit`, or None.

    None is "unread". It is not a spend of zero: a probe that did not answer must
    not look like a cycle that was free.
    """
    from . import github_token
    if github_token.gh_refusal():
        return None  # GRPH-2874: unread — the person's allowance is not the holder's
    try:
        # GRPH-2632: read the allowance of the identity the drain's calls act as.
        done = _RUN(
            ["gh", "api", "rate_limit"],
            cwd=str(repo) if repo else None,
            capture_output=True, text=True, timeout=15,
            env=github_token.env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(done, "returncode", 1) != 0:
        return None
    try:
        body = json.loads(done.stdout or "{}")
    except (ValueError, TypeError):
        return None
    resources = body.get("resources") if isinstance(body, dict) else None
    if not isinstance(resources, dict):
        return None
    graphql = _bucket(resources.get("graphql"))
    rest = _bucket(resources.get("core"))
    if graphql is None and rest is None:
        return None
    return {"graphql": graphql, "rest": rest}


def _bucket(block) -> dict | None:
    if not isinstance(block, dict):
        return None
    try:
        limit = int(block["limit"])
        remaining = int(block["remaining"])
    except (KeyError, TypeError, ValueError):
        return None
    used = block.get("used")
    try:
        used = int(used) if used is not None else limit - remaining
    except (TypeError, ValueError):
        used = limit - remaining
    return {"limit": limit, "used": used, "remaining": remaining}


def snapshot(repo: Path | str | None) -> dict | None:
    """What a cycle reads before and after. Tests replace this so the suite never asks `gh`."""
    return read_rate_limit(repo)


def cost_fields(before, after, calls: dict) -> dict:
    """Fields for the cycle event. Unread stays null, with a detail that says so."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {
            "graphql_used": None,
            "rest_used": None,
            "graphql_remaining": None,
            "rest_remaining": None,
            "detail": "github rate limit unread",
        }
    fields: dict = {"detail": "github rate limit for this cycle"}
    over: list[str] = []
    for name in ("graphql", "rest"):
        start = before.get(name)
        end = after.get(name)
        if not isinstance(start, dict) or not isinstance(end, dict):
            fields[f"{name}_used"] = None
            fields[f"{name}_remaining"] = None
            continue
        used = int(end["used"]) - int(start["used"])
        fields[f"{name}_used"] = used
        fields[f"{name}_remaining"] = int(end["remaining"])
        limit = int(end.get("limit") or 0)
        if limit > 0 and used > HOUR_SHARE * limit:
            over.append(name)
    if over:
        # Present, even empty: the key's absence is "this cycle stayed under the share".
        fields["over_share"] = over
        fields["calls"] = dict(calls)
    return fields


#: Below this share of an allowance left, the cycle writes the budget line (GRPH-2828).
LOW_SHARE = 0.20


def low_fields(after) -> dict | None:
    """The budget line's fields when GraphQL or REST is below `LOW_SHARE` left, else None.

    Both allowances are named whichever one is low: the line exists so the next
    exhaustion is seen before merges stop, and the other side says where reads can go.
    Unread is not low.
    """
    if not isinstance(after, dict):
        return None
    low: list[str] = []
    fields: dict = {}
    for name in ("graphql", "rest"):
        bucket = after.get(name)
        if not isinstance(bucket, dict):
            fields[f"{name}_remaining"] = None
            fields[f"{name}_limit"] = None
            continue
        limit = int(bucket.get("limit") or 0)
        remaining = int(bucket.get("remaining") or 0)
        fields[f"{name}_remaining"] = remaining
        fields[f"{name}_limit"] = limit
        if limit > 0 and remaining < LOW_SHARE * limit:
            low.append(name)
    if not low:
        return None
    fields["low"] = low
    fields["detail"] = (f"github budget below {int(LOW_SHARE * 100)}% left: "
                        + ", ".join(f"{n} {fields[f'{n}_remaining']}/{fields[f'{n}_limit']}"
                                    for n in ("graphql", "rest")
                                    if fields.get(f"{n}_limit") is not None))
    return fields


@contextmanager
def meter(repo: Path | str | None):
    """Log this cycle's GitHub spend when the cycle ends, including on an exception, and
    the remaining budget when either allowance is below `LOW_SHARE` (GRPH-2828).

    The same line carries the Graphban calls the cycle made, by tool (GRPH-3202):
    `api_calls` and their sum `api_calls_total`."""
    from . import observe
    from .client import CALLS

    begin_cycle()
    before = snapshot(repo)
    made = CALLS.snapshot()
    try:
        yield
    finally:
        after = snapshot(repo)
        api = CALLS.since(made, CALLS.snapshot())
        observe.emit("cycle", **cost_fields(before, after, dict(_calls)),
                     api_calls=api, api_calls_total=sum(api.values()))
        low = low_fields(after)
        if low is not None:
            observe.emit("github_budget_low", **low)


def _clean(text: str) -> str:
    return _ANSI.sub("", text or "")


def _repo_key(repo: Path | str) -> str:
    try:
        return str(Path(repo).resolve())
    except OSError:
        return str(repo)


def _rest_row(row: dict) -> bool:
    """A pull from `GET /pulls`, as opposed to a `gh pr list` JSON row a test fake returns."""
    if "html_url" in row or "merged_at" in row:
        return True
    head = row.get("head")
    return isinstance(head, dict) and ("ref" in head or "sha" in head)


def _as_gh(row: dict) -> dict:
    if not _rest_row(row):
        return row
    head = row.get("head") if isinstance(row.get("head"), dict) else {}
    merged_at = row.get("merged_at")
    state = "MERGED" if merged_at else str(row.get("state") or "").upper()
    merge_sha = row.get("merge_commit_sha")
    shaped = {
        "number": row.get("number"),
        "url": row.get("html_url") or row.get("url"),
        "title": row.get("title"),
        "body": row.get("body"),
        "headRefName": head.get("ref") or row.get("headRefName"),
        "headRefOid": head.get("sha") or row.get("headRefOid"),
        "baseRefName": ((row.get("base") or {}).get("ref") if isinstance(row.get("base"), dict)
                        else None) or row.get("baseRefName"),
        "state": state,
        "isDraft": row.get("draft") if "draft" in row else row.get("isDraft"),
        "mergeCommit": {"oid": merge_sha} if merge_sha else row.get("mergeCommit"),
    }
    return shaped


def _project(rows: list, fields: str) -> list[dict]:
    wanted = [name.strip() for name in fields.split(",") if name.strip()]
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        shaped = _as_gh(row)
        out.append({key: shaped.get(key) for key in wanted} if wanted else dict(shaped))
    return out


def _keep(row: dict, kind: str) -> bool:
    if kind != "merged" or not _rest_row(row):
        return True
    return bool(row.get("merged_at"))


def _enough(rows: list, kind: str, limit: int) -> bool:
    """Whether the page walk has what the listing asked for. For merged that is
    `limit` MERGED rows, not `limit` closed rows of any state."""
    if kind != "merged":
        return len(rows) >= limit
    return sum(1 for row in rows if isinstance(row, dict) and _keep(row, kind)) >= limit


def _endpoint(kind: str, page: int) -> str:
    # REST has no state=merged. Merged pulls are closed pulls with merged_at set.
    # sort=updated so a page-1 304 means nothing in the listing was updated.
    state = {"merged": "closed", "open": "open"}.get(kind, "all")
    return (
        f"repos/{{owner}}/{{repo}}/pulls?state={state}"
        f"&per_page={PER_PAGE}&page={page}&sort=updated&direction=desc"
    )


def _argv(kind: str, page: int, etag: str | None) -> list[str]:
    argv = ["gh", "api", "--include", "--method", "GET"]
    if etag:
        argv.extend(["-H", f"If-None-Match: {etag}"])
    argv.append(_endpoint(kind, page))
    return argv


def _split_http(stdout: str) -> tuple[int, dict[str, str], str, bool]:
    """`(status, headers, body, bare)`. `bare` is a JSON body with no HTTP envelope."""
    text = stdout or ""
    if not text.lstrip().startswith("HTTP/"):
        return 0, {}, text, True
    if "\r\n\r\n" in text:
        head, body = text.split("\r\n\r\n", 1)
    elif "\n\n" in text:
        head, body = text.split("\n\n", 1)
    else:
        head, body = text, ""
    lines = head.replace("\r\n", "\n").split("\n")
    status = 0
    match = re.match(r"HTTP/\S+\s+(\d+)", lines[0].strip() if lines else "")
    if match:
        status = int(match.group(1))
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()
    return status, headers, body, False


def _rate_line(text: str) -> str:
    for line in (text or "").splitlines():
        if "rate limit" in line.lower():
            return line.strip()[:200]
    return ""


def _not_modified(status: int, done, stdout: str) -> bool:
    if status == 304:
        return True
    err = (getattr(done, "stderr", "") or "").lower()
    head = stdout[:180].lower()
    return "http 304" in err or "http 304" in head


class _Page:
    def __init__(self) -> None:
        self.rows: list | None = None
        self.etag = ""
        self.more = False
        self.bare = False
        self.rate_line = ""
        self.not_modified = False
        self.failed = False


def _fetch(repo, kind: str, page: int, etag: str | None, run, timeout: float) -> _Page:
    got = _Page()
    try:
        done = run(_argv(kind, page, etag), timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        got.failed = True
        return got
    stdout = _clean(getattr(done, "stdout", "") or "")
    stderr = _clean(getattr(done, "stderr", "") or "")
    status, headers, body, bare = _split_http(stdout)
    if _not_modified(status, done, stdout):
        got.not_modified = True
        return got
    if getattr(done, "returncode", 1) != 0:
        got.failed = True
        got.rate_line = _rate_line(f"{stderr}\n{stdout}")
        return got
    payload = body if not bare else stdout
    try:
        data = json.loads(payload or "")
    except (ValueError, TypeError):
        got.failed = True
        return got
    if not isinstance(data, list):
        got.failed = True
        return got
    got.rows = data
    got.etag = headers.get("etag", "")
    got.bare = bare
    link = headers.get("link", "")
    got.more = 'rel="next"' in link or "rel=next" in link
    return got


def listing(repo, kind: str, fields: str, limit: int, *, run, timeout: float = 120.0):
    """`(rows, rate-limit line)`.

    `rows` is None when the listing was not read, including on a rate limit — None
    is not "no pulls". The line is set only for a rate limit. A 304 with
    a cached listing returns those rows and does not fetch again. A 304 with nothing
    cached (the cache was dropped) fetches the listing in full.
    """
    key = (_repo_key(repo), kind)
    cached = _listings.get(key)
    etag = None
    if cached and cached.get("etag") and int(cached.get("limit") or 0) >= limit:
        etag = cached["etag"]
    page = _fetch(repo, kind, 1, etag, run, timeout)
    if page.not_modified:
        if cached and cached.get("rows") is not None and int(cached.get("limit") or 0) >= limit:
            return _project(cached["rows"], fields), ""
        page = _fetch(repo, kind, 1, None, run, timeout)
    if page.not_modified or page.failed or page.rows is None:
        return None, page.rate_line
    rows = list(page.rows)
    if not page.bare:
        # The merged walk keeps going past `limit` CLOSED rows until it has `limit`
        # merged ones: closed-unmerged drafts must not crowd merged heads out of the
        # window (GRPH-2635 bounce at f5b6ffaa). MAX_PAGES bounds one refresh's cost.
        cap = MAX_PAGES if kind == "merged" else max(1, ceil(limit / PER_PAGE))
        number = 1
        more = page.more and len(page.rows) >= PER_PAGE and not _enough(rows, kind, limit)
        while more and number < cap:
            number += 1
            nxt = _fetch(repo, kind, number, None, run, timeout)
            if nxt.failed or nxt.not_modified or nxt.rows is None:
                return None, nxt.rate_line
            rows.extend(nxt.rows)
            more = nxt.more and len(nxt.rows) >= PER_PAGE and not _enough(rows, kind, limit)
    kept = [row for row in rows if isinstance(row, dict) and _keep(row, kind)]
    if len(kept) > limit:
        kept = kept[:limit]
    _listings[key] = {"rows": kept, "etag": page.etag, "limit": limit}
    return _project(kept, fields), ""
