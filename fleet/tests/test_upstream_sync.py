"""Contribution targets read with the watcher person's GitHub login (GRPH-3556, P170).

The target is read on the watcher's machine with that person's `gh` login and the outcome is
reported to the server with its time; no request carries the login. A refused login reports
the target unreadable, never up to date.

Sabotage:
(a) make `read_target` return readable=True on a failed `gh` call -> the refused-login test fails.
(b) send the `gh` environment/token in the report body -> the no-login test fails.
(c) drop the `targets()` call from `watch` -> the wiring test fails.
(d) post a target other than the one `read_target` was given -> the posted-body test fails.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from gbfleet import cli, upstream_sync, watcher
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
