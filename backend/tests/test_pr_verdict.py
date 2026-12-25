"""The verdict on the pull request (GRPH-3051, GRPH-P149).

Each acceptance point has a test here that fails when its behaviour is removed. GitHub is a
fake (`FakeGitHub`) behind `pr_verdict._call`, the one seam every request goes through, so the
tests read the requests that were SENT, not what the module meant to send. The verdicts are
taken through the MCP `sign_off` and `bounce` tools, so a fleet path that stops calling the
module fails here as well as the module itself.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest

from app.services import outside_review, pr_verdict

PR = "https://github.com/acme/widgets/pull/7"
HEAD = "a" * 40
NEW_HEAD = "b" * 40
APP = "widgets-reviewer[bot]"
EVIDENCE = [{"kind": "test", "detail": "it adds a — test_adds_a passed"},
            {"kind": "test", "detail": "tests pass — 12 passed"}]
REASON = ("Two defects.\n- src/a.py:12 divides by zero when the list is empty\n"
          "- tests/test_a.py:3 asserts nothing\n- docs/x.md:1 is not in this PR")


class FakeGitHub:
    """Answers the requests `pr_verdict` makes and records every one."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.head = HEAD
        self.author = "outside-builder"
        self.fail = 0  # answer this many POSTs to /reviews with a 502
        self.reviews: dict[int, dict] = {}
        # One thread a person opened before Graphban looked; it must stay open.
        self.threads = [{"id": "T-human", "isResolved": False, "first": 1}]

    def __call__(self, method, url, token, body=None):
        path = url.removeprefix(pr_verdict.API)
        self.calls.append((method, path, body))
        if method == "GET" and path == "/repos/acme/widgets/pulls/7":
            return 200, {"head": {"sha": self.head}, "user": {"login": self.author}}
        if method == "POST" and path == "/repos/acme/widgets/pulls/7/reviews":
            if self.fail:
                self.fail -= 1
                return 502, {"message": "Bad Gateway"}
            if body["event"] in ("APPROVE", "REQUEST_CHANGES") and self.author == APP:
                return 422, {"message": "Unprocessable Entity", "errors": [
                    "Can not approve your own pull request"]}
            rid = 100 + len(self.reviews)
            ids = []
            for c in body.get("comments") or []:
                cid = 9000 + len(self.threads)
                self.threads.append({"id": f"T-{cid}", "isResolved": False, "first": cid})
                ids.append(cid)
            self.reviews[rid] = {**body, "comment_ids": ids}
            return 200, {"id": rid}
        m = re.fullmatch(r"/repos/acme/widgets/pulls/7/reviews/(\d+)/comments\?per_page=100",
                         path)
        if method == "GET" and m:
            return 200, [{"id": i} for i in self.reviews[int(m.group(1))]["comment_ids"]]
        if method == "POST" and path == "/graphql":
            if body["query"].startswith("mutation"):
                t = next(t for t in self.threads if t["id"] == body["variables"]["id"])
                t["isResolved"] = True
                return 200, {"data": {"resolveReviewThread": {"thread": t}}}
            nodes = [{"id": t["id"], "isResolved": t["isResolved"],
                      "comments": {"nodes": [{"databaseId": t["first"]}]}} for t in self.threads]
            return 200, {"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}}
        return 404, {"message": f"no fake for {method} {path}"}

    def posted(self) -> list[dict]:
        """The reviews GitHub accepted, oldest first (a refused or failed POST is not one)."""
        return list(self.reviews.values())

    def sent_events(self) -> list[str]:
        """The `event` of every review POST that was SENT, refused ones included."""
        return [b["event"] for m, p, b in self.calls if m == "POST" and p.endswith("/reviews")]

    def open_threads(self) -> set[str]:
        return {t["id"] for t in self.threads if not t["isResolved"]}


def _call(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}},
                    headers={"X-API-Key": key})
    return r.json()["result"]


def _mcp(client, key, name, args):
    res = _call(client, key, name, args)
    assert not res.get("isError"), res
    return json.loads(res["content"][0]["text"])


def _key(client, auth, name):
    return client.post("/api/api-keys", json={"name": name, "project_id": "alpha"},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(pr_verdict, "_call", fake)
    monkeypatch.setattr(pr_verdict, "_token", lambda db, item, o, r: "tok")
    monkeypatch.setattr(pr_verdict, "_app_login", lambda db: APP)
    return fake


@pytest.fixture()
def request_(client, auth, monkeypatch, gh):
    """Project alpha owns acme/widgets; an outside credential asked for a review of PR 7;
    an independent reviewer has claimed it. Returns `(item_id, reviewer_key, agent_id)`."""
    monkeypatch.setattr(outside_review, "fetch_changed_files",
                        lambda db, pid, o, r, n: ["src/a.py", "tests/test_a.py"])
    monkeypatch.setattr(outside_review, "fetch_head_repo", lambda db, pid, o, r, n: f"{o}/{r}")
    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    assert client.patch("/api/projects/alpha", json={"repo_url": "https://github.com/acme/widgets"},
                        headers=auth).status_code == 200
    outside = _key(client, auth, "outside")
    out = _mcp(client, outside, "request_review",
               {"pr": PR, "acceptance": ["it adds a", "tests pass"]})
    rk = _key(client, auth, "reviewer")
    agent = _mcp(client, rk, "register_agent", {"role_hint": "worker"})["agent_id"]
    claim = _mcp(client, rk, "claim_review", {"agent_id": agent, "wait_seconds": 0})
    assert claim["claimed"] is True and claim["item"]["id"] == out["id"], claim
    return out["id"], rk, agent


def _sign_off(client, rk, agent, item_id, commit=HEAD):
    # An outside PR has no worktree base and no head receipt for these to compare against.
    waive = {"commit_is_not_the_base": "outside pull request: no worktree was cut",
             "commit_is_the_head": "outside pull request: the head is read from GitHub"}
    return _mcp(client, rk, "sign_off", {"id": item_id, "agent_id": agent, "commit": commit,
                                         "evidence": EVIDENCE, "waive": waive})


def _bounce(client, rk, agent, item_id, reason=REASON):
    return _mcp(client, rk, "bounce", {"id": item_id, "agent_id": agent,
                                       "reason": reason + f"\nReviewed at commit {HEAD}"})


def _item(item_id):
    from app.db import SessionLocal
    from app.models import Item

    s = SessionLocal()
    try:
        item = s.get(Item, item_id)
        return {"status": item.status, "pr": dict(item.pr or {}),
                "evidence": list(item.evidence or [])}
    finally:
        s.close()


# ---- a bounce --------------------------------------------------------------------------------


def test_a_bounce_posts_one_review_requesting_changes_with_a_thread_per_finding(
        client, request_, gh):
    """Sabotage: drop `comments` from `_post_review`'s payload, or stop calling
    `post_verdict` from `fleet.bounce`, and this fails."""
    item_id, rk, agent = request_
    out = _bounce(client, rk, agent, item_id)
    assert out["status"] == "next"
    posted = gh.posted()
    assert len(posted) == 1
    review = posted[0]
    assert review["event"] == "REQUEST_CHANGES" and review["commit_id"] == HEAD
    assert "divides by zero" in review["body"]
    # One thread per finding that names a changed file and a line; docs/x.md is not changed.
    assert [(c["path"], c["line"]) for c in review["comments"]] == [
        ("src/a.py", 12), ("tests/test_a.py", 3)]
    v = _item(item_id)["pr"]
    assert v["verdict"]["state"] == "posted" and len(v["threads_opened"]) == 2


# ---- a sign-off ------------------------------------------------------------------------------


def test_a_sign_off_posts_one_approving_review_naming_the_commit_and_each_point(
        client, request_, gh):
    """Sabotage: post the review without `commit_id`, or leave a point out of the body."""
    item_id, rk, agent = request_
    assert _sign_off(client, rk, agent, item_id)["status"] == "done"
    posted = gh.posted()
    assert len(posted) == 1
    review = posted[0]
    assert review["event"] == "APPROVE" and review["commit_id"] == HEAD
    assert HEAD in review["body"]
    assert "- it adds a — proved by: it adds a — test_adds_a passed" in review["body"]
    assert "- tests pass — proved by: tests pass — 12 passed" in review["body"]


def test_a_sign_off_resolves_the_threads_graphban_opened_and_no_others(client, request_, gh):
    """The builder fixes the bounce; the next sign-off resolves Graphban's two threads and
    leaves the person's open. Sabotage: resolve every open thread, and T-human closes."""
    item_id, rk, agent = request_
    _bounce(client, rk, agent, item_id)
    assert gh.open_threads() == {"T-human", "T-9001", "T-9002"}
    from app.db import SessionLocal
    from app.models import Item

    s = SessionLocal()
    try:  # the outside builder pushed its fix and sent the item back for review
        it = s.get(Item, item_id)
        it.status, it.claimed_by, it.bounce_pinned_to = "review", None, None
        s.commit()
    finally:
        s.close()
    _sign_off(client, rk, agent, item_id)
    assert gh.open_threads() == {"T-human"}
    v = _item(item_id)["pr"]
    assert sorted(v["verdict"]["resolved_threads"]) == ["T-9001", "T-9002"]
    assert v["threads_opened"] == []


# ---- the App opened the pull request ---------------------------------------------------------


def test_when_the_app_is_the_prs_author_a_comment_is_posted_instead(client, request_, gh):
    """GitHub refuses an approval from the PR's own author, and the author is known before
    anything is sent: the only review POST is the comment. Sabotage: force `as_author = False`
    in `_send`, and an APPROVE is sent first (the 422 fallback then recovers, which is why
    the events SENT are asserted and not only the review that landed)."""
    item_id, rk, agent = request_
    gh.author = APP
    _sign_off(client, rk, agent, item_id)
    assert gh.sent_events() == ["COMMENT"]
    review = gh.posted()[-1]
    assert review["event"] == "COMMENT"
    assert "posted as a comment" in review["body"] and "approve" in review["body"]
    v = _item(item_id)["pr"]["verdict"]
    assert v["state"] == "posted" and v["as_author"] is True


def test_when_the_app_is_the_prs_author_a_bounce_never_sends_a_request_for_changes(
        client, request_, gh):
    """The same up-front detection on the other verdict: no REQUEST_CHANGES goes out."""
    item_id, rk, agent = request_
    gh.author = APP
    _bounce(client, rk, agent, item_id)
    assert gh.sent_events() == ["COMMENT"]
    review = gh.posted()[-1]
    assert "posted as a comment" in review["body"] and "request changes" in review["body"]
    assert [(c["path"], c["line"]) for c in review["comments"]] == [
        ("src/a.py", 12), ("tests/test_a.py", 3)]


def test_a_refusal_for_the_authors_own_pr_falls_back_to_a_comment(client, request_, gh,
                                                                   monkeypatch):
    """The App's login is not known here, but GitHub says it is the author: still a comment."""
    monkeypatch.setattr(pr_verdict, "_app_login", lambda db: "")
    item_id, rk, agent = request_
    gh.author = APP
    _bounce(client, rk, agent, item_id)
    events = [r["event"] for r in gh.posted()]
    assert events == ["COMMENT"]
    assert gh.sent_events() == ["REQUEST_CHANGES", "COMMENT"]  # refused, then the comment
    assert gh.posted()[0]["comments"]  # the threads still land on a comment review


# ---- the head moved during the review --------------------------------------------------------


def test_a_verdict_for_a_commit_that_is_no_longer_the_head_is_saved_and_posts_nothing(
        client, request_, gh):
    """Sabotage: return False from `hold_if_stale`, and the item goes to done with an
    approval posted for a commit nobody reviewed."""
    item_id, rk, agent = request_
    gh.head = NEW_HEAD
    out = _sign_off(client, rk, agent, item_id)
    assert out["status"] == "review"
    assert gh.posted() == []
    it = _item(item_id)
    assert it["status"] == "review"
    v = it["pr"]["verdict"]
    assert v["state"] == "stale" and v["commit"] == HEAD and v["head"] == NEW_HEAD
    assert any("nothing was posted to GitHub" in (e.get("detail") or "")
               for e in it["evidence"])
    # The item waits for a review of the new head: it can be claimed again.
    again = _mcp(client, rk, "claim_review", {"agent_id": agent, "wait_seconds": 0})
    assert again["claimed"] is True and again["item"]["id"] == item_id


def test_a_bounce_for_a_moved_head_saves_its_findings_and_keeps_the_item_in_review(
        client, request_, gh):
    item_id, rk, agent = request_
    gh.head = NEW_HEAD
    out = _bounce(client, rk, agent, item_id)
    assert out["status"] == "review" and gh.posted() == []
    it = _item(item_id)
    assert any("divides by zero" in (e.get("detail") or "") for e in it["evidence"])
    # The new head is reviewed: claimable again, and a sign-off on it posts.
    again = _mcp(client, rk, "claim_review", {"agent_id": agent, "wait_seconds": 0})
    assert again["claimed"] is True and again["item"]["id"] == item_id
    assert _sign_off(client, rk, agent, item_id, commit=NEW_HEAD)["status"] == "done"
    assert [r["event"] for r in gh.posted()] == ["APPROVE"]


# ---- a failed post ---------------------------------------------------------------------------


def test_a_failed_post_leaves_the_verdict_in_place_and_shows_on_the_item(client, request_, gh):
    """Sabotage: let `PostFailed` propagate out of `post_verdict`, and sign_off errors."""
    item_id, rk, agent = request_
    gh.fail = 99
    assert _sign_off(client, rk, agent, item_id)["status"] == "done"
    it = _item(item_id)
    assert it["status"] == "done"
    v = it["pr"]["verdict"]
    assert v["state"] == "failed" and "502" in v["error"] and v["attempts"] == 1
    assert any("could not be posted" in (e.get("detail") or "") and "verdict stands"
               in (e.get("detail") or "") for e in it["evidence"])


def test_a_failed_post_is_retried_after_its_backoff(client, request_, gh):
    from app.db import SessionLocal
    from app.models import Item, utcnow

    item_id, rk, agent = request_
    gh.fail = 3  # every try inside the sign-off call
    _sign_off(client, rk, agent, item_id)
    assert _item(item_id)["pr"]["verdict"]["state"] == "failed"
    s = SessionLocal()
    try:
        assert pr_verdict.retry_failed(s) == 0  # still inside its backoff
        it = s.get(Item, item_id)
        it.pr = {**it.pr, "verdict": {**it.pr["verdict"],
                                      "retry_after": (utcnow() - timedelta(seconds=1)).isoformat()}}
        s.commit()
        assert pr_verdict.retry_failed(s) == 1
    finally:
        s.close()
    v = _item(item_id)["pr"]["verdict"]
    assert v["state"] == "posted" and v["attempts"] == 2
    assert [r["event"] for r in gh.posted()] == ["APPROVE"]


# ---- what is not an outside review -----------------------------------------------------------


def test_an_item_that_is_not_an_outside_review_posts_nothing():
    class It:
        tags = ["prd"]
        pr = {"url": PR}
        github_url = PR

    assert pr_verdict.is_outside(It()) is False


def test_findings_name_a_file_and_line_on_the_pr():
    got = pr_verdict.findings(REASON, ["src/a.py", "tests/test_a.py"])
    assert [(f["path"], f["line"]) for f in got] == [("src/a.py", 12), ("tests/test_a.py", 3)]
    assert pr_verdict.findings("no file named here", ["src/a.py"]) == []


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", ".gitignore", ".env.example",
                                  "Makefile", "docker/Dockerfile"])
def test_a_finding_on_a_dot_file_or_a_file_with_no_extension_gets_its_thread(path):
    """A leading dot is part of the name. Sabotage: `lstrip("./")` in place of
    `removeprefix("./")` strips it, the path stops matching the PR's files, and the finding
    silently gets no thread."""
    got = pr_verdict.findings(f"- {path}:12 is wrong", [path, "src/a.py"])
    assert [(f["path"], f["line"]) for f in got] == [(path, 12)]
    # Without the PR's file list the thread still names the path as written, dot included.
    if "/" in path or "." in path:
        assert [f["path"] for f in pr_verdict.findings(f"`{path}`:12 is wrong")] == [path]


def test_a_finding_is_read_as_the_pr_spells_the_path_and_only_dot_slash_is_dropped():
    files = [".github/workflows/CI.yml", "src/a.py"]
    got = pr_verdict.findings("./.github/workflows/ci.yml:7 pins nothing\n./src/a.py:2 x", files)
    assert [(f["path"], f["line"]) for f in got] == [(".github/workflows/CI.yml", 7),
                                                     ("src/a.py", 2)]


def test_a_time_or_an_address_is_not_read_as_a_finding():
    assert pr_verdict.findings("ran at 12:30, see https://example.com:8080/x and a:1") == []
    # With the PR's files known, only a changed file counts, wherever it sits on the line.
    got = pr_verdict.findings("at 12:30 the run hit src/a.py:9", ["src/a.py"])
    assert [(f["path"], f["line"]) for f in got] == [("src/a.py", 9)]


def test_a_bounce_on_a_workflow_file_opens_its_thread(client, auth, monkeypatch, gh):
    """End to end through the MCP `bounce`: a PR that changes `.github/workflows/ci.yml`
    gets a thread on that exact path."""
    monkeypatch.setattr(outside_review, "fetch_changed_files",
                        lambda db, pid, o, r, n: [".github/workflows/ci.yml"])
    monkeypatch.setattr(outside_review, "fetch_head_repo", lambda db, pid, o, r, n: f"{o}/{r}")
    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    client.patch("/api/projects/alpha", json={"repo_url": "https://github.com/acme/widgets"},
                 headers=auth)
    out = _mcp(client, _key(client, auth, "outside"), "request_review",
               {"pr": PR, "acceptance": ["ci runs"]})
    rk = _key(client, auth, "reviewer")
    agent = _mcp(client, rk, "register_agent", {"role_hint": "worker"})["agent_id"]
    _mcp(client, rk, "claim_review", {"agent_id": agent, "wait_seconds": 0})
    _bounce(client, rk, agent, out["id"],
            reason="- .github/workflows/ci.yml:12 the job never runs the tests")
    review = gh.posted()[0]
    assert review["event"] == "REQUEST_CHANGES"
    assert [(c["path"], c["line"]) for c in review["comments"]] == [
        (".github/workflows/ci.yml", 12)]
