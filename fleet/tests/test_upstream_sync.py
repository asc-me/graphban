"""Contribution targets read with the watcher person's GitHub login (GRPH-3556, P170).

The target is read on the watcher's machine with that person's `gh` login and the outcome is
reported to the server with its time; no request carries the login. A refused login reports
the target unreadable, never up to date.

Sabotage:
(a) make `read_target` return readable=True on a failed `gh` call -> the refused-login test fails.
(b) send the `gh` environment/token in the report body -> the no-login test fails.
(c) drop the `targets()` call from `watch` -> the wiring test fails.
(d) post a target other than the one `read_target` was given -> the posted-body test fails.
(e) put the source repo back into `_target_cache_key` -> distinct sources refresh again.
(f) pass the watcher state directory from `_watch` / `_watch_reviews` -> each event refreshes.
"""
from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

import httpx
import pytest

from gbfleet import cli, hostos, upstream_sync, watcher
from gbfleet.client import Graphban, SPEND_LIMITS_PATH

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
REPO = "github.com/acme/app"
TARGET = "github.com/upstream/project"
SECRET = "ghp_person_local_login_secret"


def test_a_refused_github_login_reads_the_target_unreadable(monkeypatch):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)

    def refused(argv, **kw):
        assert argv == ["gh", "api", "repos/upstream/project", "--jq", ".full_name"]
        return subprocess.CompletedProcess(
            argv, 1, "", "You are not logged into any GitHub hosts. Run gh auth login")

    monkeypatch.setattr(upstream_sync.subprocess, "run", refused)
    reading = upstream_sync.read_target(TARGET, repo_path="/tmp/app")
    assert reading.readable is False
    assert reading.detail == "GitHub login refused"
    assert reading.checked_at == NOW.isoformat()


def test_a_readable_target_is_reported_as_readable(monkeypatch):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)

    def ok(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, "upstream/project\n", "")

    monkeypatch.setattr(upstream_sync.subprocess, "run", ok)
    reading = upstream_sync.read_target(TARGET, repo_path="/tmp/app")
    assert reading.readable is True
    assert reading.checked_at == NOW.isoformat()


@pytest.mark.parametrize("event", [None, "prd-approved", "review-ready"])
def test_a_refused_login_reports_unreadable_and_never_sends_the_login(monkeypatch, tmp_path, event):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda repo: REPO)
    monkeypatch.setenv("GH_TOKEN", SECRET)

    def refused(argv, **kw):
        # The local gh login lives in this machine's environment; it must not reach the box.
        assert kw.get("env") is None
        return subprocess.CompletedProcess(
            argv, 1, "", "gh: Bad credentials (HTTP 401)")

    monkeypatch.setattr(upstream_sync.subprocess, "run", refused)
    seen: list[httpx.Request] = []
    setting = {
        "repo": REPO, "method": "fork", "target_repo": TARGET, "target_branch": "trunk",
        "auto_merge": False, "never_sent_paths": [],
        "target_state": "readable", "target_checked_at": "2026-12-31T12:00:00+00:00",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == SPEND_LIMITS_PATH:
            assert event and request.method == "GET" and not request.url.params
            return httpx.Response(200, json={"project_id": "core", "deployment": None, "org": None})
        if request.method == "GET":
            assert request.url.path == "/api/projects/core/contributions"
            assert request.url.params.get("repo") == REPO
            return httpx.Response(200, json={"contributions": [setting]})
        assert request.method == "POST"
        assert request.url.path == "/api/projects/core/contributions/target-report"
        body = json.loads(request.content)
        assert body == {"repo": REPO, "target_repo": TARGET, "readable": False,
                        "checked_at": NOW.isoformat()}
        return httpx.Response(200, json={**setting, "target_state": "unreadable",
                                         "target_checked_at": NOW.isoformat()})

    transport = httpx.MockTransport(handle)
    if event:
        argv = ["until", "--on", event, "--adapter", "claude", "--server",
                "http://graphban.invalid", "--repo", str(tmp_path)]
        args = cli.build_parser().parse_args(argv)
        args._argv = argv[1:]
        assert args.project == ""
        monkeypatch.setenv(cli.API_KEY_ENV, "gbk_watcher")
        monkeypatch.setattr(cli, "_adopt_service_key", lambda args, key: key)
        monkeypatch.setattr(cli, "Graphban", lambda **kw: Graphban(**kw, transport=transport))
        monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
        monkeypatch.setattr(watcher, "reviewer_up_args", lambda *a, **kw: ("anthropic", "", ["up"]))
        results = []

        def cycle(view, *, targets, **kw):
            results.append(targets())

        monkeypatch.setattr(watcher, "watch", cycle)
        monkeypatch.setattr(watcher, "watch_reviews", cycle)
        assert cli._until(args) == 0
        saved, = results
    else:
        client = Graphban("http://graphban.invalid", "gbk_watcher", project_id="core",
                          transport=transport)
        saved = watcher.report_target_reads(client, repo=tmp_path)

    assert saved is not None and saved["target_state"] == "unreadable"
    assert len(seen) == (3 if event else 2)
    for request in seen:
        blob = (str(request.url) + json.dumps(dict(request.headers))
                + request.content.decode("utf-8", "replace"))
        assert SECRET not in blob
        assert "login" not in json.loads(request.content or b"{}")


def test_a_readable_login_reports_readable(monkeypatch, tmp_path):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda repo: REPO)
    monkeypatch.setattr(
        upstream_sync.subprocess, "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "upstream/project\n", ""))

    posted = {}
    setting = {
        "repo": REPO, "method": "fork", "target_repo": TARGET, "target_branch": "trunk",
        "auto_merge": False, "never_sent_paths": [],
        "target_state": "unknown", "target_checked_at": None,
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"contributions": [setting]})
        posted.update(json.loads(request.content))
        return httpx.Response(200, json={**setting, "target_state": "readable",
                                         "target_checked_at": NOW.isoformat()})

    client = Graphban("http://graphban.invalid", "gbk_watcher", project_id="core",
                      transport=httpx.MockTransport(handle))
    saved = watcher.report_target_reads(client, repo=tmp_path)
    assert saved is not None and saved["target_state"] == "readable"
    assert posted == {"repo": REPO, "target_repo": TARGET, "readable": True,
                      "checked_at": NOW.isoformat()}


def test_the_posted_body_names_the_target_read_target_was_given(monkeypatch, tmp_path):
    """The report names the target handed to `read_target`, not a target read later."""
    given: dict[str, str] = {}

    def read(target_repo, **kw):
        given["target"] = target_repo
        return upstream_sync.TargetReading(True, NOW.isoformat(), "read")

    monkeypatch.setattr(upstream_sync, "local_origin", lambda repo: REPO)
    monkeypatch.setattr(upstream_sync, "read_target", read)
    monkeypatch.setattr(upstream_sync, "target_capabilities",
                        lambda *a, **kw: (None, None))
    posted: dict = {}
    setting = {
        "repo": REPO, "method": "fork", "target_repo": TARGET, "target_branch": "trunk",
        "auto_merge": False, "never_sent_paths": [],
        "target_state": "unknown", "target_checked_at": None,
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"contributions": [setting]})
        posted.update(json.loads(request.content))
        return httpx.Response(200, json={**setting, "target_state": "readable",
                                         "target_checked_at": NOW.isoformat()})

    client = Graphban("http://graphban.invalid", "gbk_watcher", project_id="core",
                      transport=httpx.MockTransport(handle))
    saved = watcher.report_target_reads(client, repo=tmp_path)
    assert saved is not None
    assert given["target"] == TARGET
    assert posted["target_repo"] == given["target"]


def test_watch_runs_the_target_report_each_cycle(tmp_path):
    calls: list[int] = []

    class View:
        def prds(self):
            return []

    class Record:
        name = "test-drain"

        def prds(self):
            return []

    watcher.watch(
        View(), directory=tmp_path, start=lambda rec: None, every=1,
        record=Record(), report=lambda: None, targets=lambda: calls.append(1),
        settle=lambda: None,
    )
    assert calls == [1]


# ---- PR answer and target branch counts (GRPH-3717, P170) -----------------------------------

def test_an_archived_or_pr_disabled_target_cannot_open_a_pr():
    assert upstream_sync.can_open_pr(
        TARGET, metadata={"archived": True, "has_pull_requests": True,
                          "pull_request_creation_policy": "all",
                          "permissions": {"push": True}}) is False
    assert upstream_sync.can_open_pr(
        TARGET, metadata={"archived": False, "has_pull_requests": False,
                          "pull_request_creation_policy": "all",
                          "permissions": {"push": True}}) is False
    assert upstream_sync.can_open_pr(
        TARGET, metadata={"archived": False, "disabled": True,
                          "has_pull_requests": True,
                          "pull_request_creation_policy": "all"}) is False


def test_can_open_pr_uses_the_creation_policy_and_never_guesses():
    assert upstream_sync.can_open_pr(
        TARGET, metadata={"archived": False, "has_pull_requests": True,
                          "pull_request_creation_policy": "all",
                          "permissions": {"pull": True, "push": False}}) is True
    assert upstream_sync.can_open_pr(
        TARGET, metadata={"archived": False, "has_pull_requests": True,
                          "pull_request_creation_policy": "collaborators_only",
                          "permissions": {"pull": True, "push": True}}) is True
    # Collaborator-only and no write permission: a read cannot tell a read-only
    # collaborator from a public reader, so the answer is unknown, never false.
    assert upstream_sync.can_open_pr(
        TARGET, metadata={"archived": False, "has_pull_requests": True,
                          "pull_request_creation_policy": "collaborators_only",
                          "permissions": {"pull": True, "push": False}}) is None
    # No policy field and no write permission: unknown, never a guess.
    assert upstream_sync.can_open_pr(
        TARGET, metadata={"archived": False,
                          "permissions": {"pull": True, "push": False}}) is None
    assert upstream_sync.can_open_pr(TARGET, metadata={}) is None


def test_a_readable_but_blocked_target_shows_readable_yes_and_open_pr_no(monkeypatch, tmp_path):
    """Acceptance: readable yes, opening no, from the watcher's own read."""
    monkeypatch.setattr(upstream_sync, "read_target", lambda *a, **kw: upstream_sync.TargetReading(
        True, NOW.isoformat(), "read"))

    def gh(argv, **kw):
        if argv[:3] == ["gh", "api", "repos/upstream/project"] and "--jq" not in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "archived": True, "has_pull_requests": True,
                "pull_request_creation_policy": "all",
                "default_branch": "trunk",
                "permissions": {"pull": True, "push": False},
            }), "")
        if argv[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"search": {
                "issueCount": 0, "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [],
            }}}), "")
        raise AssertionError(argv)

    monkeypatch.setattr(upstream_sync.subprocess, "run", gh)
    can, branches = upstream_sync.target_capabilities(TARGET, repo_path=tmp_path)
    assert can is False
    assert branches == [{"name": "trunk", "merged_count": 0}]


def test_branch_counts_follow_the_setup_rule_busiest_first_and_at_most_twenty(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def gh(argv, **kw):
        seen.append(argv)
        if argv[:2] == ["gh", "api"] and "graphql" in argv:
            blob = " ".join(argv)
            assert "is:pr is:merged merged:>=2026-12-02" in blob
            return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"search": {
                "issueCount": 4,
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [
                    {"baseRef": {"name": "release"}},
                    {"baseRef": {"name": "release"}},
                    {"baseRef": {"name": "main"}},
                    {"baseRef": None},
                ],
            }}}), "")
        raise AssertionError(argv)

    monkeypatch.setattr(upstream_sync.subprocess, "run", gh)
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    got = upstream_sync.read_branch_merge_counts(
        TARGET, repo_path=tmp_path, default_branch="main")
    assert got == [
        {"name": "release", "merged_count": 2},
        {"name": "main", "merged_count": 1},
    ]
    # At most twenty rows even with many branches.
    many = [{"baseRef": {"name": f"b{i:02d}"}} for i in range(25)]
    monkeypatch.setattr(upstream_sync, "_graphql", lambda *a, **kw: {"search": {
        "issueCount": 25, "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": many}})
    capped = upstream_sync.read_branch_merge_counts(
        TARGET, repo_path=tmp_path, default_branch="main")
    assert len(capped) == 20
    assert all(row["merged_count"] == 1 for row in capped[:20])


def test_a_failed_branch_read_is_none_not_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(upstream_sync.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "boom"))
    assert upstream_sync.read_branch_merge_counts(
        TARGET, repo_path=tmp_path, default_branch="main") is None


def test_branch_counts_are_refreshed_at_most_every_six_hours(monkeypatch, tmp_path):
    calls: list[str] = []

    def counts(target, **kw):
        calls.append(target)
        return [{"name": "main", "merged_count": 2}]

    monkeypatch.setattr(upstream_sync, "read_branch_merge_counts", counts)
    state = tmp_path / "target-reads"
    first = upstream_sync.target_branch_counts(
        state, REPO, TARGET, repo_path=tmp_path, default_branch="main", now=NOW)
    assert first == [{"name": "main", "merged_count": 2}]
    assert len(calls) == 1
    later = datetime.fromtimestamp(NOW.timestamp() + 5 * 3600, tz=timezone.utc)
    same = upstream_sync.target_branch_counts(
        state, REPO, TARGET, repo_path=tmp_path, default_branch="main", now=later)
    assert same == first and len(calls) == 1
    after = datetime.fromtimestamp(NOW.timestamp() + 6 * 3600 + 1, tz=timezone.utc)
    upstream_sync.target_branch_counts(
        state, REPO, TARGET, repo_path=tmp_path, default_branch="main", now=after)
    assert len(calls) == 2


@pytest.mark.parametrize("result", [[{"name": "main", "merged_count": 2}], None])
def test_overlapping_watchers_share_one_refresh(monkeypatch, tmp_path, result):
    """Hold the first read open until the second watcher reaches the same target."""
    started = Event()
    overlap = Event()
    calls = []
    lock = hostos.lock_exclusive

    def observe_lock(fd):
        try:
            lock(fd)
        except hostos.AlreadyLocked:
            overlap.set()
            raise

    def counts(target, **kw):
        calls.append(target)
        if started.is_set():
            # Without exclusion the second caller reaches GitHub too.
            overlap.set()
        else:
            started.set()
            assert overlap.wait(10)
        return result

    monkeypatch.setattr(hostos, "lock_exclusive", observe_lock)
    monkeypatch.setattr(upstream_sync, "read_branch_merge_counts", counts)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(upstream_sync.target_branch_counts, tmp_path, "one/fork",
                            TARGET, now=NOW)
        assert started.wait(10)
        second = pool.submit(upstream_sync.target_branch_counts, tmp_path, "two/fork",
                             "upstream/project", now=NOW)
        assert first.result() == second.result() == result
    assert calls == [TARGET]


def test_distinct_sources_share_one_refresh_for_the_same_target(monkeypatch, tmp_path):
    """The six-hour limit is per target. A second source, and another spelling of the
    same target, reuse the refresh; a different target does not."""
    calls: list[str] = []

    def counts(target, **kw):
        calls.append(target)
        return []

    monkeypatch.setattr(upstream_sync, "read_branch_merge_counts", counts)
    state = tmp_path / "shared"
    reads: list[int] = []
    asks = (
        ("a/fork", "upstream/project"),
        ("a/fork", "upstream/project"),
        ("b/fork", "upstream/project"),
        ("b/fork", "github.com/upstream/project"),
        ("b/fork", "https://github.com/upstream/project.git"),
        ("a/fork", "upstream/other"),
    )
    for repo, target in asks:
        upstream_sync.target_branch_counts(state, repo, target, now=NOW)
        reads.append(len(calls))
    assert reads == [1, 1, 1, 1, 1, 2]
    assert calls == ["upstream/project", "upstream/other"]


@pytest.mark.parametrize("event", ["prd-approved", "review-ready"])
def test_every_watcher_refreshes_branch_counts_from_one_directory(monkeypatch, tmp_path, event):
    """Both watcher commands pass the shared cache, not `state_dir(event)`."""
    shared = tmp_path / "target-branches"
    seen: list[Path] = []

    def record(client, *, repo, directory=None, **kw):
        seen.append(Path(directory) if directory is not None else Path())
        return {"target_state": "readable"}

    monkeypatch.setattr(upstream_sync, "branch_counts_cache_dir", lambda: shared)
    monkeypatch.setattr(watcher, "report_target_reads", record)
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / "watchers" / name)
    monkeypatch.setattr(watcher, "reviewer_up_args", lambda *a, **kw: ("anthropic", "", ["up"]))
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_watcher")
    monkeypatch.setattr(cli, "_adopt_service_key", lambda args, key: key)
    argv = ["until", "--on", event, "--adapter", "claude", "--server",
            "http://graphban.invalid", "--repo", str(tmp_path)]
    args = cli.build_parser().parse_args(argv)
    args._argv = argv[1:]

    def cycle(view, *, targets, **kw):
        targets()

    monkeypatch.setattr(watcher, "watch", cycle)
    monkeypatch.setattr(watcher, "watch_reviews", cycle)
    assert cli._until(args) == 0
    assert seen == [shared]
    assert seen[0] != tmp_path / "watchers" / event


def test_a_readable_report_sends_the_pr_answer_and_branch_counts_without_the_login(
        monkeypatch, tmp_path):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda repo: REPO)
    secret = "ghp_person_local_login_secret"

    def gh(argv, **kw):
        if argv[:4] == ["gh", "api", "repos/upstream/project", "--jq"]:
            return subprocess.CompletedProcess(argv, 0, "upstream/project\n", "")
        if argv[:3] == ["gh", "api", "repos/upstream/project"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "archived": False, "has_pull_requests": True,
                "pull_request_creation_policy": "all",
                "default_branch": "trunk",
                "permissions": {"pull": True, "push": False},
            }), "")
        if argv[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"search": {
                "issueCount": 1, "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"baseRef": {"name": "trunk"}}],
            }}}), "")
        raise AssertionError(argv)

    monkeypatch.setattr(upstream_sync.subprocess, "run", gh)
    posted: dict = {}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"contributions": [{
                "repo": REPO, "method": "fork", "target_repo": TARGET,
                "target_branch": "trunk", "auto_merge": False, "never_sent_paths": [],
                "target_state": "unknown", "target_checked_at": None,
            }]})
        posted.update(json.loads(request.content))
        return httpx.Response(200, json={"repo": REPO, "target_state": "readable"})

    client = Graphban("http://graphban.invalid", "gbk_watcher", project_id="core",
                      transport=httpx.MockTransport(handle))
    saved = watcher.report_target_reads(client, repo=tmp_path,
                                        directory=tmp_path / "state")
    assert saved is not None
    assert posted == {
        "repo": REPO, "target_repo": TARGET, "readable": True,
        "checked_at": NOW.isoformat(), "can_open_pr": True,
        "branches": [{"name": "trunk", "merged_count": 1}],
    }
    blob = json.dumps(posted)
    assert secret not in blob and "permissions" not in blob and "archived" not in blob
