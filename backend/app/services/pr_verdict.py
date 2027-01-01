"""The verdict on the pull request (GRPH-3051, GRPH-P149 "The verdict on the pull request").

An outside review (`outside_review.request_review`) ends in a sign-off or a bounce like any
item. This module carries that verdict to the pull request, where the builder's tools and
people already look:

- **A bounce** posts one review that requests changes: the reason as its body, and one thread
  per finding that names a file and line (`path/to/file.py:42 …` on a line of the reason).
- **A sign-off** posts one approving review for the exact commit, listing each acceptance
  point and the test that proved it, and resolves the threads Graphban opened — only those.
  A PR card that counts open threads as failing would otherwise keep a fixed PR red.
- **The App opened the PR.** GitHub refuses an approval or a request for changes from a pull
  request's own author, so the verdict is posted as a comment review that says so.
- **The head moved.** A verdict for a commit that is no longer the PR's head posts nothing:
  it is saved on the item, which stays in `review` for the new head (`hold_if_stale`).
- **A failed post never changes the verdict.** It is recorded on `item.pr["verdict"]` and as a
  note, and `retry_failed` tries it again.
- **A post is resumable, and the review is posted once.** The moment GitHub accepts the
  review it is saved on `item.pr["verdict"]` (`review_posted`, `review_id`) and committed. A
  later step that fails — resolving the threads, reading back the threads a bounce opened —
  is retried on its own; the review is never posted a second time. The review POST itself is
  sent once per try (never re-sent inside a try), and each review carries a hidden marker
  naming its verdict, so a review GitHub accepted whose answer never arrived is found and
  adopted on the retry instead of posted again.

GitHub is reached as the App installation `ci_pull._github_token` resolves for the repository
(the outside builder's own App, created private under their account), else the box's token.
"""
# area: cloud
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Item, utcnow
from app.services import items as items_svc

OUTSIDE_TAG = "outside-review"
API = "https://api.github.com"
_TIMEOUT = 20.0
#: Tries inside one verdict call before it is recorded as failed.
_TRIES = 3
#: Total tries (this call and `retry_failed`) before a post is left for a person.
MAX_ATTEMPTS = 10
_PR = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?$", re.I)
#: A finding: a path and a line on it (`path:42`), anywhere on a line of the bounce reason.
#: The path is any run of path characters starting a token, so a dot-file (`.gitignore`,
#: `.github/workflows/ci.yml`) and a file with no extension (`Makefile`) are both read; which
#: candidate is a file is decided in `findings`, against the PR's changed files.
_FINDING = re.compile(r"(?<![\w.\-/:`])`?(?P<path>[\w.\-/]+)`?:(?P<line>\d+)")
#: The commit a bounce reason names: "commit abc1234", "at abc1234", "head abc1234".
_REASON_COMMIT = re.compile(r"\b(?:commit|at|head|sha)\s+`?([0-9a-f]{7,40})\b", re.I)

APPROVE = "approve"
REQUEST_CHANGES = "request_changes"


class PostFailed(Exception):
    """GitHub did not take the post; the message says why."""


# ---- what this module acts on ----------------------------------------------------------------


def is_outside(item: Item) -> bool:
    """An item filed by `request_review`: tagged and carrying the pull request it reviews."""
    return OUTSIDE_TAG in (item.tags or []) and pr_address(item) is not None


def pr_address(item: Item) -> tuple[str, str, int] | None:
    pr = item.pr if isinstance(item.pr, dict) else {}
    m = _PR.match(str(pr.get("url") or item.github_url or "").strip())
    return (m.group(1), m.group(2), int(m.group(3))) if m else None


def reviewed_commit(item: Item, commit: str | None = None, reason: str = "") -> str:
    """The commit a verdict is about: the one the reviewer named, a commit its reason names,
    else the newest head the ledger knows. "" when nobody has said."""
    c = (commit or "").strip().lower()
    if c:
        return c
    m = _REASON_COMMIT.search(reason or "")
    if m:
        return m.group(1).lower()
    from app.services.fleet import known_heads
    heads = known_heads(item)
    return heads[0] if heads else ""


def findings(reason: str, files: list[str] | None = None) -> list[dict]:
    """One `{path, line, body}` per line of `reason` naming a file and line. When the PR's
    changed files are known, the path must be one of them — GitHub refuses a thread on a file
    the pull request does not change, so any other finding is left in the body — and the
    thread carries the path as the PR spells it. Only a leading `./` is dropped: a leading
    dot is part of the name (`.github/…`, `.gitignore`). With no file list, a candidate has
    to look like a path (a `/` or a `.` in it) so that `12:30` is not read as a file."""
    known = {f.lower(): f for f in (files or [])}
    out: list[dict] = []
    for raw in (reason or "").splitlines():
        text = raw.strip().lstrip("-*").strip()
        for m in _FINDING.finditer(text):
            path = m.group("path").removeprefix("./")
            if known:
                path = known.get(path.lower(), "")
            elif "/" not in path and "." not in path:
                path = ""
            if path:
                out.append({"path": path, "line": int(m.group("line")), "side": "RIGHT",
                            "body": text})
                break
    return out


# ---- GitHub ----------------------------------------------------------------------------------


def _call(method: str, url: str, token: str, body: dict | None = None) -> tuple[int, Any]:
    """One request to GitHub. The seam the tests replace; returns `(status, json or None)`."""
    from app.services import ci_pull

    try:
        resp = httpx.request(method, url, headers=ci_pull._headers(token), json=body,
                             timeout=_TIMEOUT)
    except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
        return 0, {"message": type(exc).__name__}
    try:
        data = resp.json()
    except (ValueError, TypeError):
        data = None
    return int(resp.status_code), data


def _message(data: Any) -> str:
    if isinstance(data, dict):
        msg = str(data.get("message") or "")
        errs = data.get("errors")
        if isinstance(errs, list) and errs:
            msg += " — " + "; ".join(str(e.get("message") if isinstance(e, dict) else e)
                                     for e in errs)
        return msg
    return ""


def _gh(method: str, path: str, token: str, body: dict | None = None,
        ok: tuple[int, ...] = (200, 201), tries: int = _TRIES) -> Any:
    """`_call` with transient failures (no answer, 5xx, 429) tried again; a refusal raises.
    `tries=1` for a request that must not be repeated blind (posting a review)."""
    status, data = 0, None
    for _ in range(tries):
        status, data = _call(method, f"{API}{path}", token, body)
        if status in ok:
            return data
        if status and status < 500 and status != 429:
            break
    raise PostFailed(f"GitHub answered {status or 'nothing'} to {method} {path}"
                     + (f": {_message(data)}" if _message(data) else ""))


def _graphql(token: str, query: str, variables: dict) -> dict:
    data = _gh("POST", "/graphql", token, {"query": query, "variables": variables})
    if not isinstance(data, dict) or data.get("errors"):
        raise PostFailed(f"GitHub's GraphQL refused: {_message(data) or data}")
    return data.get("data") or {}


def _token(db: Session, item: Item, owner: str, repo: str) -> str:
    from app.services import ci_pull

    holder = ci_pull._github_token(db, item.project_id, owner, repo)
    if not holder.token:
        raise PostFailed(holder.problem or f"no GitHub token for {owner}/{repo}")
    return holder.token


def _app_login(db: Session) -> str:
    """The login GitHub shows for the box's App (`<slug>[bot]`), or ""."""
    from app.services import github_app

    row = github_app.get_row(db)
    return f"{row.slug}[bot]".lower() if row is not None and row.slug else ""


def current_head(db: Session, item: Item) -> str | None:
    """The PR's head commit on GitHub now, or None when it could not be read."""
    where = pr_address(item)
    if where is None:
        return None
    owner, repo, number = where
    try:
        pull = _gh("GET", f"/repos/{owner}/{repo}/pulls/{number}", _token(db, item, owner, repo))
    except PostFailed:
        return None
    sha = str(((pull or {}).get("head") or {}).get("sha") or "").lower()
    return sha or None


# ---- the head moved during the review --------------------------------------------------------


def hold_if_stale(db: Session, item: Item, *, kind: str, agent_id: str,
                  commit: str | None = None, reason: str = "",
                  evidence: list | None = None) -> bool:
    """A verdict for a commit that is no longer the PR's head: saved on the item, nothing
    posted, and the item stays in `review` for the new head. True when it held the verdict
    (the caller then stops); False when the verdict may proceed — including when the head
    could not be read, which the post then reports."""
    if not is_outside(item):
        return False
    reviewed = reviewed_commit(item, commit, reason)
    if not reviewed:
        return False
    head = current_head(db, item)
    if not head or items_svc.same_commit(reviewed, head):
        return False
    verb = "signed off" if kind == APPROVE else "sent back"
    note = (f"outside review: {agent_id} {verb} {reviewed[:12]}, but the pull request's head "
            f"is now {head[:12]} — the verdict is saved here and nothing was posted to GitHub; "
            "the new head needs its own review")
    if reason.strip():
        note += f". Findings: {reason.strip()}"
    incoming = items_svc.normalize_evidence(evidence or []) + [{"kind": "note", "detail": note}]
    item.evidence = items_svc.append_evidence(item.evidence, incoming)
    item.pr = {**(item.pr or {}), "verdict": {
        "kind": kind, "state": "stale", "commit": reviewed, "head": head, "by": agent_id,
        "reason": reason.strip(), "at": utcnow().isoformat()}}
    item.head_commit = head
    item.review_claimed_by = None
    item.review_claimed_at = None
    db.commit()
    db.refresh(item)
    return True


# ---- posting ---------------------------------------------------------------------------------


def _proof(point: str, evidence: list) -> str:
    """The newest `{kind: test}` receipt naming the point, the way `acceptance_coverage`
    reads coverage; or a sentence saying nothing named it."""
    want = point.strip().lower()
    for e in reversed(evidence or []):
        if isinstance(e, dict) and e.get("kind") == "test" and want \
                and want in str(e.get("detail") or "").lower():
            return str(e.get("detail")).strip()
    return "no test receipt names this point"


def _points(item: Item) -> list[str]:
    stored = (item.pr or {}).get("acceptance")
    if isinstance(stored, list):
        return [str(p) for p in stored]
    from app.services.fleet import parse_acceptance
    return parse_acceptance(item.description or "")[0]


def approval_body(item: Item, commit: str, agent_id: str, *, as_author: bool = False) -> str:
    lines = []
    if as_author:
        lines += ["Graphban's verdict is posted as a comment: GitHub does not let the App that "
                  "opened this pull request approve it.", ""]
    lines += [f"Graphban signed this off at commit {commit}, reviewed by {agent_id} ({item.key}).",
              ""]
    lines += _no_ci_lines(item)
    lines += ["## Acceptance"]
    settled = _settled(item, commit)
    for p in _points(item):
        if p in settled:
            lines.append(f"- {p} — not checked by the reviewer; settled by a person: {settled[p]}")
        else:
            lines.append(f"- {p} — proved by: {_proof(p, item.evidence or [])}")
    extra = [p for p in settled if p not in _points(item)]
    if extra:
        lines += ["", "## Not checked by the reviewer, settled by a person"]
        lines += [f"- {p}: {settled[p]}" for p in extra]
    return "\n".join(lines)


def _no_ci_lines(item: Item) -> list[str]:
    """GRPH-3052: a verdict on a repository with no CI says so and names the command run."""
    from app.services import outside_review
    command = outside_review.no_ci_command_of(item.evidence or [])
    if command is None:
        return []
    return [f"No CI ran: this repository has none. The reviewer ran `{command}` itself.", ""]


def _settled(item: Item, commit: str) -> dict[str, str]:
    """Points a person settled at the signed-off commit (a settlement of an older head is
    not about this one)."""
    from app.services import outside_review
    return {p: str(e.get("detail") or "")
            for p, e in outside_review.settled(item, commit).items()}


def changes_body(item: Item, reason: str, agent_id: str, *, as_author: bool = False,
                 unthreaded: list[dict] | None = None) -> str:
    lines = []
    if as_author:
        lines += ["Graphban's verdict is posted as a comment: GitHub does not let the App that "
                  "opened this pull request request changes on it.", ""]
    lines += [f"Graphban sent this back ({item.key}, reviewed by {agent_id}):", "",
              reason.strip()]
    if unthreaded:
        lines += ["", "These findings could not be placed on the diff, so they are listed here:"]
        lines += [f"- {f['path']}:{f['line']} — {f['body']}" for f in unthreaded]
    return "\n".join(lines)


def _own_pr_refusal(exc: PostFailed) -> bool:
    text = str(exc).lower()
    return "422" in text and ("own pull request" in text or "your own" in text)


def _post_review(token: str, owner: str, repo: str, number: int, *, event: str, body: str,
                 commit: str, comments: list[dict]) -> dict:
    payload: dict = {"event": event, "body": body}
    if commit:
        payload["commit_id"] = commit
    if comments:
        payload["comments"] = comments
    # One try. No answer, or a 5xx, does not say whether GitHub took the review, and sending
    # it again blind is how a pull request ends up with two. The retry looks for it first.
    out = _gh("POST", f"/repos/{owner}/{repo}/pulls/{number}/reviews", token, payload, tries=1)
    return out if isinstance(out, dict) else {}


def _marker(item: Item, verdict: dict) -> str:
    """A hidden line that names this one verdict in the review's body (GitHub does not render
    an HTML comment). `at` is when the verdict was given, so a second bounce at the same
    commit is a different verdict with a different marker."""
    return (f"<!-- graphban-verdict {item.key} {verdict.get('kind')} "
            f"{verdict.get('commit') or '-'} {verdict.get('at') or '-'} -->")


def _find_posted(token: str, owner: str, repo: str, number: int, marker: str) -> dict | None:
    """The review on the pull request that carries `marker`, or None."""
    for page in range(1, 11):
        batch = _gh("GET", f"/repos/{owner}/{repo}/pulls/{number}/reviews"
                    f"?per_page=100&page={page}", token) or []
        for r in batch:
            if isinstance(r, dict) and marker in str(r.get("body") or ""):
                return r
        if len(batch) < 100:
            break
    return None


def _review_comment_ids(token: str, owner: str, repo: str, number: int, review_id) -> list[int]:
    data = _gh("GET", f"/repos/{owner}/{repo}/pulls/{number}/reviews/{review_id}/comments"
               "?per_page=100", token)
    return [int(c["id"]) for c in (data or []) if isinstance(c, dict) and c.get("id")]


_THREADS = """query($owner:String!,$repo:String!,$number:Int!,$after:String){
  repository(owner:$owner,name:$repo){pullRequest(number:$number){
    reviewThreads(first:100,after:$after){pageInfo{hasNextPage endCursor}
      nodes{id isResolved comments(first:1){nodes{databaseId}}}}}}}"""
_RESOLVE = """mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id isResolved}}}"""


def resolve_opened_threads(token: str, owner: str, repo: str, number: int,
                           opened: list[int]) -> list[str]:
    """Resolve the open threads whose first comment is one Graphban posted; no others."""
    mine = {int(i) for i in opened or []}
    if not mine:
        return []
    resolved: list[str] = []
    after = None
    for _ in range(20):
        data = _graphql(token, _THREADS, {"owner": owner, "repo": repo, "number": number,
                                          "after": after})
        threads = (((data.get("repository") or {}).get("pullRequest") or {})
                   .get("reviewThreads") or {})
        for t in threads.get("nodes") or []:
            first = ((t.get("comments") or {}).get("nodes") or [{}])[0] or {}
            if t.get("isResolved") or int(first.get("databaseId") or 0) not in mine:
                continue
            _graphql(token, _RESOLVE, {"id": t["id"]})
            resolved.append(str(t["id"]))
        page = threads.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    return resolved


def _keep(db: Session, item: Item, verdict: dict) -> None:
    item.pr = {**(item.pr or {}), "verdict": dict(verdict)}
    db.commit()


def _post_once(db: Session, item: Item, verdict: dict, token: str, owner: str, repo: str,
               number: int) -> None:
    """Get this verdict's one review onto the pull request and SAVE that it is there, before
    anything else is tried. Raises PostFailed when GitHub did not take it."""
    pull = _gh("GET", f"/repos/{owner}/{repo}/pulls/{number}", token) or {}
    author = str((pull.get("user") or {}).get("login") or "").lower()
    app = _app_login(db)
    as_author = bool(app and author == app)
    kind, commit, agent = verdict["kind"], verdict.get("commit") or "", verdict.get("by") or ""
    marker = _marker(item, verdict)
    reason = verdict.get("reason") or ""
    threads = [] if kind == APPROVE else findings(reason, list((item.pr or {}).get("files") or []))
    unthreaded = False

    def post(a: bool, comments: list[dict], listed: list[dict] | None = None) -> dict:
        if kind == APPROVE:
            event = "COMMENT" if a else "APPROVE"
            body = approval_body(item, commit, agent, as_author=a)
        else:
            event = "COMMENT" if a else "REQUEST_CHANGES"
            body = changes_body(item, reason, agent, as_author=a, unthreaded=listed)
        return _post_review(token, owner, repo, number, event=event,
                            body=f"{body}\n\n{marker}", commit=commit, comments=comments)

    # An earlier try failed without saying whether GitHub took the review (no answer, a 5xx,
    # a fault after the POST): look for it before posting, and adopt it if it is there.
    review = (_find_posted(token, owner, repo, number, marker)
              if verdict.get("state") != "pending" else None)
    if review is not None:
        as_author = str(review.get("state") or "").upper() == "COMMENTED" or as_author
    else:
        try:
            try:
                review = post(as_author, threads)
            except PostFailed as exc:
                if as_author or not _own_pr_refusal(exc):
                    raise
                as_author = True
                review = post(True, threads)
        except PostFailed as exc:
            # A finding on a line outside the diff makes GitHub refuse the whole review: post
            # it once more with the findings in the body, so the verdict still lands.
            if not threads or "422" not in str(exc):
                raise
            review = post(as_author, [], listed=threads)
            threads, unthreaded = [], True
    verdict.update(review_posted=True, review_id=review.get("id"), as_author=as_author,
                   threaded=bool(threads), unthreaded=unthreaded)
    _keep(db, item, verdict)


def _send(db: Session, item: Item, verdict: dict) -> None:
    """Carry `verdict` to the pull request, from wherever an earlier try stopped: the review
    if it is not there yet, then the step that follows it. Updates `verdict` in place;
    raises PostFailed naming what GitHub refused, with `verdict["step"]` saying where."""
    owner, repo, number = pr_address(item)  # type: ignore[misc]
    token = _token(db, item, owner, repo)
    if not verdict.get("review_posted"):
        verdict["step"] = "review"
        _post_once(db, item, verdict, token, owner, repo, number)
    if verdict["kind"] == APPROVE:
        verdict["step"] = "resolve_threads"
        done = resolve_opened_threads(token, owner, repo, number,
                                      list((item.pr or {}).get("threads_opened") or []))
        verdict["resolved_threads"] = list(dict.fromkeys(
            list(verdict.get("resolved_threads") or []) + done))
    elif verdict.get("threaded") and verdict.get("review_id"):
        verdict["step"] = "read_threads"
        verdict["threads_opened"] = _review_comment_ids(token, owner, repo, number,
                                                        verdict["review_id"])
    else:
        verdict["threads_opened"] = []


#: What a failure after the review landed is called on the item.
_STEP_FAILED = {
    "resolve_threads": "the threads Graphban opened could not be resolved",
    "read_threads": "the threads it opened could not be read back, so a later sign-off cannot "
                    "resolve them yet",
}


def _attempt(db: Session, item: Item) -> dict:
    verdict = dict((item.pr or {}).get("verdict") or {})
    verdict["attempts"] = int(verdict.get("attempts") or 0) + 1
    name = str(verdict.get("kind") or "").replace("_", " ")
    try:
        _send(db, item, verdict)
    except PostFailed as exc:
        verdict.update(state="failed", error=str(exc), retry_after=(
            utcnow() + timedelta(minutes=2 ** min(verdict["attempts"], 6))).isoformat())
        again = ("it is tried again" if verdict["attempts"] < MAX_ATTEMPTS
                 else "it will not be tried again — a person does it")
        if verdict.get("review_posted"):
            # The review is on the pull request and stays the only one: the retry does the
            # step that failed, not the review.
            note = (f"outside review: the {name} review is posted on the pull request, but "
                    f"{_STEP_FAILED.get(verdict.get('step'), 'a later step failed')} "
                    f"(try {verdict['attempts']}): {exc}. No second review is posted; {again}")
        else:
            note = (f"outside review: the {name} verdict could not be posted to the pull "
                    f"request (try {verdict['attempts']}): {exc}. The verdict stands; {again}")
        item.pr = {**(item.pr or {}), "verdict": verdict}
        item.evidence = items_svc.append_evidence(item.evidence, [{"kind": "note",
                                                                    "detail": note}])
        db.commit()
        return verdict
    verdict.update(state="posted", error="", posted_at=utcnow().isoformat())
    verdict.pop("step", None)
    verdict.pop("retry_after", None)
    pr = {**(item.pr or {}), "verdict": verdict}
    if verdict["kind"] == APPROVE:
        pr["threads_opened"] = []  # every thread Graphban opened is resolved now
    elif verdict.get("threads_opened"):
        pr["threads_opened"] = list(dict.fromkeys(
            list(pr.get("threads_opened") or []) + verdict["threads_opened"]))
    item.pr = pr
    db.commit()
    return verdict


def post_verdict(db: Session, item: Item, *, kind: str, agent_id: str,
                 commit: str | None = None, reason: str = "") -> dict | None:
    """Post the verdict just recorded on an outside-review item. Never raises: the verdict is
    already committed, and a post that fails is recorded on the item for `retry_failed`."""
    if not is_outside(item):
        return None
    reviewed = reviewed_commit(item, commit, reason)
    item.pr = {**(item.pr or {}), "verdict": {
        "kind": kind, "state": "pending", "commit": reviewed, "by": agent_id,
        "reason": (reason or "").strip(), "at": utcnow().isoformat(), "attempts": 0}}
    db.commit()
    try:
        return _attempt(db, item)
    except Exception as exc:  # noqa: BLE001 — the verdict must survive any posting fault
        db.rollback()
        verdict = {**((item.pr or {}).get("verdict") or {}), "state": "failed",
                   "error": f"{type(exc).__name__}: {exc}"}
        item.pr = {**(item.pr or {}), "verdict": verdict}
        db.commit()
        return verdict


def retry_failed(db: Session, project_id: str | None = None) -> int:
    """Post again every verdict whose post failed, has tries left and whose backoff has
    passed. Run on each CI pull pass (`ci_pull.run_once`). Returns how many posted."""
    q = select(Item).where(Item.status.in_(("done", "next", "in_progress", "blocked")),
                           Item.github_url.is_not(None), Item.github_url != "")
    if project_id:
        q = q.where(Item.project_id == project_id)
    posted = 0
    for item in db.scalars(q):
        if not is_outside(item):
            continue
        v = (item.pr or {}).get("verdict") or {}
        if v.get("state") != "failed" or int(v.get("attempts") or 0) >= MAX_ATTEMPTS:
            continue
        if v.get("retry_after") and datetime.fromisoformat(v["retry_after"]) > utcnow():
            continue
        # A verdict that a later review has replaced is not posted late.
        if (v.get("kind") == APPROVE) != (item.status == "done"):
            continue
        if _attempt(db, item).get("state") == "posted":
            posted += 1
    return posted
