"""Per-cycle GitHub cost, and the listings that used to be re-read in full (GRPH-2635).

`gh api rate_limit` does not spend the primary quota. A conditional GET that comes
back 304 does not either, and it costs no GraphQL points because it is not GraphQL.

The cache is ours (`github_etags`), not `gh --cache`, which would answer without asking
GitHub. It is held in memory and on disk, so a restart does not pay for the listing again
(GRPH-3384).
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
_listings: dict[tuple[str, str, str], dict] = {}
_calls: Counter[str] = Counter()
#: Of this cycle's calls, how many GitHub answered 304 and so did not charge.
_free = 0
# Rate-limit reads only. Tests replace this; patching subprocess.run would also
# replace git, which `until.run` needs while it is proving the cycle log.
_RUN = subprocess.run

#: Logins refused since this process started. It only grows; `reset` leaves it alone.
_losses = 0


def reset() -> None:
    """Drop the run's auth answers, listing cache, and call counts."""
    from . import github_etags, github_pulls

    global _free
    _auth.clear()
    _listings.clear()
    _calls.clear()
    _free = 0
    github_pulls.clear()
    github_etags.reset()


def begin_cycle() -> None:
    """A new cycle's call list. A confirmed login and listings last the whole run; a PR
    status read lasts the cycle (GRPH-2828)."""
    from . import github_pulls

    global _free
    _calls.clear()
    _free = 0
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
    """A credential refusal forgets the cached auth answer. Any other miss does not.
    A 304 is counted as a free call."""
    global _free
    if done is None or getattr(done, "returncode", 0) == 0:
        return
    stdout = _clean(getattr(done, "stdout", "") or "")
    if _not_modified(_split_http(stdout)[0], done):
        _free += 1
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
    `api_calls` and their sum `api_calls_total`. For detail reads it also says
    why each reached the server (GRPH-3509)."""
    from . import observe
    from .client import CALLS

    begin_cycle()
    before = snapshot(repo)
    made, reasons = CALLS.snapshot()
    try:
        yield
    finally:
        after = snapshot(repo)
        tools_after, reasons_after = CALLS.snapshot()
        api = CALLS.since(made, tools_after)
        observe.emit("cycle", **cost_fields(before, after, dict(_calls)),
                     calls_charged=max(0, sum(_calls.values()) - _free), calls_free=_free,
                     api_calls=api, api_calls_total=sum(api.values()),
                     get_item_details_by_reason=CALLS.since(reasons, reasons_after))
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


def cross_repository(head: dict, base: dict) -> bool | None:
    """False only when both repository names were read and they are the same.

    None when either name is missing. A deleted fork, or a payload that never named
    the head repository, is not "this repository" — False would be that claim
    (GRPH-3562).
    """
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else None
    base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else None
    if not head_repo or not base_repo:
        return None
    head_name = str(head_repo.get("full_name") or "").strip()
    base_name = str(base_repo.get("full_name") or "").strip()
    if not head_name or not base_name:
        return None
    return head_name != base_name


def _as_gh(row: dict) -> dict:
    if not _rest_row(row):
        return row
    head = row.get("head") if isinstance(row.get("head"), dict) else {}
    base = row.get("base") if isinstance(row.get("base"), dict) else {}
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
        "baseRefName": base.get("ref") or row.get("baseRefName"),
        "isCrossRepository": cross_repository(head, base),
        "state": state,
        "isDraft": row.get("draft") if "draft" in row else row.get("isDraft"),
        "mergeCommit": {"oid": merge_sha} if merge_sha else row.get("mergeCommit"),
    }
    if isinstance(row.get("labels"), list):  # GRPH-3488: names only, as `gh pr list` prints
        shaped["labels"] = [{"name": x.get("name")} if isinstance(x, dict) else {"name": x}
                            for x in row["labels"]]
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
    if not _rest_row(row):
        return True
    if kind == "merged":
        return bool(row.get("merged_at"))
    if kind == "closed":
        return not row.get("merged_at")
    return True


def _enough(rows: list, kind: str, limit: int) -> bool:
    """Whether the page walk has what the listing asked for. For merged that is
    `limit` MERGED rows, not `limit` closed rows of any state."""
    if kind != "merged":
        return len(rows) >= limit
    return sum(1 for row in rows if isinstance(row, dict) and _keep(row, kind)) >= limit


def _endpoint(kind: str, page: int) -> str:
    # REST has no state=merged. Merged pulls are closed pulls with merged_at set.
    # sort=updated so a page-1 304 means nothing in the listing was updated.
    state = {"merged": "closed", "closed": "closed", "open": "open"}.get(kind, "all")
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


#: `gh api` on a 304 with no `--include` envelope to read: `gh: HTTP 304` on stderr.
_GH_304 = re.compile(r"\bHTTP 304\b")


def _not_modified(status: int, done) -> bool:
    """Whether GitHub answered 304.

    The status line `_split_http` parsed decides when there is one. A 200 whose body
    mentions "HTTP 304" (a PR titled "Fix HTTP 304 handling") is a 200: reading the body
    for the words answered a changed head with the stored one (GRPH-3384 bounce at
    f668fca84232). With no status line, only a failed `gh` saying so on stderr counts."""
    if status:
        return status == 304
    if getattr(done, "returncode", 1) == 0:
        return False
    return bool(_GH_304.search(_clean(getattr(done, "stderr", "") or "")))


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
    if _not_modified(status, done):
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


def _seen(rows: list) -> dict[str, str]:
    """`{number: updated_at}` of one page, to tell next time which rows have not moved."""
    return {str(row.get("number")): str(row.get("updated_at"))
            for row in rows if isinstance(row, dict) and row.get("updated_at")}


def _reaches_known(rows: list, cached: dict) -> bool:
    """True when this page holds a row unchanged since the cached read. The listing is
    newest-updated first, so every change since that read sorts above such a row, and is
    on this page."""
    seen = cached.get("seen") or {}
    return any(seen.get(number) == updated for number, updated in _seen(rows).items())


def _number(row: dict):
    return row.get("number")


#: What a stored row holds besides its number, as `_as_gh` writes it.
_ROW_TEXT = ("url", "title", "body", "headRefName", "headRefOid", "baseRefName", "state")


def _usable_rows(rows) -> bool:
    """Whether stored rows are what `listing` wrote: objects with a whole PR number, text
    where callers read text. A row that is not is damage (`[1, {...}]` used to raise in the
    page-1 shortcut), and so is the listing that holds it."""
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, dict) or type(row.get("number")) is not int:
            return False
        if any(not isinstance(row.get(name), (str, type(None))) for name in _ROW_TEXT):
            return False
        if (not isinstance(row.get("isDraft"), (bool, type(None)))
                or not isinstance(row.get("mergeCommit"), (dict, type(None)))):
            return False
    return True


def _usable_page(page) -> dict | None:
    """A later page worth a conditional read, or None when that stored page is damaged."""
    from . import github_etags

    if not isinstance(page, dict):
        return None
    if (not _usable_rows(page.get("rows")) or not github_etags.usable_etag(page.get("etag"))
            or not isinstance(page.get("more"), bool) or not isinstance(page.get("full"), bool)):
        return None
    return page


def _usable_listing(cached, limit: int) -> dict | None:
    """A stored listing this read may trust.

    Every field the walk reads is checked here: a limit that is not a whole number, a row
    that is not an object, an ETag that cannot be a header. Any of them is damage: the
    caller asks GitHub in full. Nothing here or after it may raise before that ask."""
    from . import github_etags

    if not isinstance(cached, dict) or not _usable_rows(cached.get("rows")):
        return None
    kept = cached.get("limit")
    if type(kept) is not int or kept < limit:
        return None
    etag = cached.get("etag")
    if etag is not None and etag != "" and not github_etags.usable_etag(etag):
        return None
    seen = cached.get("seen") or {}
    pages = cached.get("pages") or {}
    if not isinstance(seen, dict) or not isinstance(pages, dict):
        return None
    if not all(isinstance(stamp, str) for stamp in seen.values()):
        return None
    if any(_usable_page(page) is None for page in pages.values()):
        return None
    return cached


def stored(repo, kind: str, fields: str) -> tuple[list[dict] | None, str]:
    """`(rows, version)` of the listing as `listing` last stored it. Calls nothing (GRPH-3488).

    The rows are what a drain on this host last read, for its own work, so they can be
    behind GitHub. `rows` is None when nothing usable is stored. `version` is the same
    text for as long as no read has stored the listing anew with other ETags.
    """
    from . import github_etags

    key = (github_etags.identity(), _repo_key(repo), kind)
    cached = _usable_listing(github_etags.load(repo, f"listing:{kind}") or _listings.get(key), 0)
    if not cached:
        return None, ""
    pages = cached.get("pages") or {}
    version = json.dumps([cached.get("etag") or "",
                          sorted((number, page.get("etag")) for number, page in pages.items())])
    return _project(cached["rows"], fields), version


def listing(repo, kind: str, fields: str, limit: int | None, *, run, timeout: float = 120.0):
    """`(rows, reason)`.

    `rows` is None when the listing was not read, including on a rate limit — None
    is not "no pulls". The reason is set for a rate limit or an incomplete required
    listing. A 304 with
    a cached listing returns those rows and does not fetch again. A 304 with nothing
    cached (the cache was dropped) fetches the listing in full.

    For open or closed PRs, limit=None requires the whole listing within MAX_PAGES. A
    caller deciding whether to open a PR needs proof that there is no next page
    (GRPH-3562, GRPH-3739).

    When page 1 changed (GRPH-3384): `merged` and `all` rows never leave their listing, so
    a page 1 that reaches a row already known is laid over the cached rows and no later
    page is read. An open PR does leave the open listing, without showing on any page, so
    there every later page is asked for, conditionally.
    """
    from . import github_etags

    require_complete = limit is None
    if require_complete:
        if kind not in ("open", "closed"):
            raise ValueError("a complete listing is only supported for open or closed PRs")
        limit = MAX_PAGES * PER_PAGE
    # A 304 for a drain's bounded view cannot prove that it reached the last page.
    cache_kind = "open:complete" if require_complete else kind
    name = f"listing:{cache_kind}"
    key = (github_etags.identity(), _repo_key(repo), cache_kind)
    cached = _usable_listing(_listings.get(key) or github_etags.load(repo, name), limit)
    etag = cached.get("etag") if cached else None
    if kind == "open" and cached and cached.get("pages"):
        etag = None  # a PR closed on a later page leaves page 1 as it was
    page = _fetch(repo, kind, 1, etag, run, timeout)
    if page.not_modified:
        if cached:
            return _project(cached["rows"], fields), ""
        page = _fetch(repo, kind, 1, None, run, timeout)
    if page.not_modified or page.failed or page.rows is None:
        return None, page.rate_line
    rows = list(page.rows)
    pages: dict[str, dict] = {}
    more = False
    if not page.bare:
        # The merged walk keeps going past `limit` CLOSED rows until it has `limit`
        # merged ones: closed-unmerged drafts must not crowd merged heads out of the
        # window (GRPH-2635 bounce at f5b6ffaa). MAX_PAGES bounds one refresh's cost.
        cap = MAX_PAGES if kind == "merged" else max(1, ceil(limit / PER_PAGE))
        number = 1
        more = page.more and (require_complete or (
            len(page.rows) >= PER_PAGE and not _enough(rows, kind, limit)
        ))
        if more and cached and kind != "open" and _reaches_known(page.rows, cached):
            fresh = {_number(row) for row in page.rows if isinstance(row, dict)}
            rows.extend(row for row in cached["rows"] if _number(row) not in fresh)
            more = False
        while more and number < cap:
            number += 1
            old = (_usable_page((cached.get("pages") or {}).get(str(number)))
                   if cached else None)
            nxt = _fetch(repo, kind, number, old["etag"] if old else None, run, timeout)
            if nxt.not_modified and old:
                nxt.rows, nxt.etag, nxt.more = old["rows"], old["etag"], old["more"]
                full = old["full"]
            elif nxt.failed or nxt.not_modified or nxt.rows is None:
                return None, nxt.rate_line
            else:
                full = len(nxt.rows) >= PER_PAGE
            if kind == "open" and nxt.etag:
                pages[str(number)] = {"etag": nxt.etag, "more": nxt.more, "full": full,
                                      "rows": _project(nxt.rows, "")}
            rows.extend(nxt.rows)
            more = nxt.more and (require_complete or (full and not _enough(rows, kind, limit)))
    if require_complete and (page.bare or more or len(rows) > limit):
        return None, f"the {kind} PR listing is incomplete"
    kept = [row for row in rows if isinstance(row, dict) and _keep(row, kind)]
    if len(kept) > limit:
        kept = kept[:limit]
    # Stored as `gh` shapes them: a REST pull carries two whole repository objects.
    entry = {"rows": _project(kept, ""), "etag": page.etag, "limit": limit,
             "seen": _seen(page.rows), "pages": pages}
    _listings[key] = entry
    github_etags.save(repo, name, entry)
    return _project(kept, fields), ""
