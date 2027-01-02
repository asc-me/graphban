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
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event

import httpx
import pytest

from gbfleet import cli, hostos, service as service_mod, upstream_sync, watcher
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


# ---- Noticing and squash resolution (GRPH-3561, P170) --------------------------------------

def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True)
    return done.stdout.strip()


def _init_git(path: Path, branch: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch)
    _git(path, "config", "user.email", "watcher@example.invalid")
    _git(path, "config", "user.name", "Watcher Test")
    return path


def _commit_file(repo: Path, name: str, text: str, message: str) -> str:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _two_branches(tmp_path: Path) -> tuple[Path, Path]:
    """A fork on `main` and a target repository on `trunk`, sharing one base commit."""
    fork = _init_git(tmp_path / "fork", "main")
    target = _init_git(tmp_path / "target", "trunk")
    _commit_file(fork, "base.txt", "base\n", "base")
    # The fork's origin answers the integration-branch fetch with its local main here; the
    # real-repository test below uses a separate bare origin.
    _git(fork, "remote", "add", "origin", str(fork))
    base = _git(fork, "rev-parse", "HEAD")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _git(target, "reset", "-q", "--hard", base)
    _commit_file(target, "target-only.txt", "one\n", "target one")
    _commit_file(target, "target-only.txt", "two\n", "target two")
    _commit_file(fork, "fork-only.txt", "ours\n", "fork work")
    return fork, target


def test_a_failed_fetch_is_a_failed_look_with_its_time_and_no_zero_behind(monkeypatch, tmp_path):
    fork, _target = _two_branches(tmp_path)
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "_target_url",
                        lambda _repo: str(tmp_path / "missing" / "target.git"))

    look = upstream_sync.look_at_target(
        fork, repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main",
    )

    assert look.failed is True
    assert look.looked_at == NOW.isoformat()
    assert look.behind is None
    assert look.conflict is None
    line = upstream_sync.describe_look(look)
    assert "failed look at" in line and NOW.isoformat() in line
    assert "0 commits behind" not in line
    path = upstream_sync.save_look(tmp_path / "state", look)
    saved = json.loads(path.read_text())
    assert saved["failed"] is True
    assert saved["looked_at"] == NOW.isoformat()
    assert saved["behind"] is None


def test_a_look_records_commits_behind_and_a_clean_trial_merge(monkeypatch, tmp_path):
    fork, target = _two_branches(tmp_path)
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))

    look = upstream_sync.look_at_target(
        fork, repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main",
    )

    assert look.failed is False
    assert look.behind == 2
    assert look.conflict is False
    assert look.conflict_files == ()
    assert "2 commits behind" in upstream_sync.describe_look(look)
    assert "trial merge clean" in upstream_sync.describe_look(look)


def test_a_look_records_a_conflicting_trial_merge(monkeypatch, tmp_path):
    fork, target = _two_branches(tmp_path)
    _commit_file(fork, "base.txt", "our change\n", "ours on base")
    _commit_file(target, "base.txt", "their change\n", "theirs on base")
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))

    look = upstream_sync.look_at_target(
        fork, repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main",
    )

    assert look.failed is False
    assert look.behind == 3
    assert look.conflict is True
    assert look.conflict_files == ("base.txt",)
    assert "trial merge conflicts" in upstream_sync.describe_look(look)


def test_noticing_fetches_at_most_once_every_thirty_minutes(monkeypatch, tmp_path):
    clock = [NOW]
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: clock[0])
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    calls: list[str] = []

    class Client:
        project_id = "core"

        def call(self, tool, **kw):
            assert tool == "get_context"
            return {"gitops": {"base_branch": {
                "value": "main", "source": "project_edit"}}}

        def get_contributions(self, project, *, repo=None):
            assert project == "core" and repo == REPO
            return {"contributions": [{
                "repo": REPO, "method": "fork", "target_repo": TARGET,
                "target_branch": "trunk", "auto_merge": False, "never_sent_paths": [],
                "target_state": "readable", "target_checked_at": NOW.isoformat(),
            }]}

    def look(repo_path, **kw):
        calls.append(kw["target_branch"])
        return upstream_sync.TargetLook(
            repo=REPO, target_repo=TARGET, target_branch="trunk",
            integration_branch="main", looked_at=clock[0].isoformat(),
            failed=False, behind=2, conflict=False,
        )

    monkeypatch.setattr(upstream_sync, "look_at_target", look)
    state = tmp_path / "target-moved"
    first = upstream_sync.notice_targets(Client(), repo=tmp_path, directory=state,
                                         log=lambda _line: None)
    assert len(first) == 1 and len(calls) == 1
    monkeypatch.setattr(upstream_sync, "wall_now",
                        lambda: datetime.fromtimestamp(NOW.timestamp() + 29 * 60,
                                                       tz=timezone.utc))
    second = upstream_sync.notice_targets(Client(), repo=tmp_path, directory=state,
                                          log=lambda _line: None)
    assert second == [] and len(calls) == 1
    monkeypatch.setattr(upstream_sync, "wall_now",
                        lambda: datetime.fromtimestamp(NOW.timestamp() + 31 * 60,
                                                       tz=timezone.utc))
    third = upstream_sync.notice_targets(Client(), repo=tmp_path, directory=state,
                                         log=lambda _line: None)
    assert len(third) == 1 and len(calls) == 2


def test_squash_conflict_keeps_our_version_only_when_target_equals_what_we_sent(tmp_path):
    repo = _init_git(tmp_path / "squash", "main")
    _commit_file(repo, "kept.txt", "base\n", "base kept")
    _commit_file(repo, "owner.txt", "base owner\n", "base owner")
    base = _git(repo, "rev-parse", "HEAD")

    # What we sent the target (target's version after the squash).
    _git(repo, "switch", "-q", "-c", "trunk", base)
    _commit_file(repo, "kept.txt", "sent\n", "target has our sent version")
    _commit_file(repo, "owner.txt", "owner changed\n", "target owner change")
    sent_kept = _git(repo, "rev-parse", "trunk:kept.txt")
    # What we sent for owner.txt was the base version; the owner then changed it further.
    sent_owner = _git(repo, "rev-parse", f"{base}:owner.txt")

    # Our integration branch has the sent version plus our later change, and our own owner edit.
    _git(repo, "switch", "-q", "main")
    _commit_file(repo, "kept.txt", "sent plus ours\n", "ours keeps their change and adds more")
    _commit_file(repo, "owner.txt", "our owner change\n", "our owner change")

    kept_only = upstream_sync.resolve_squash_conflicts(
        repo, "trunk", "main", {"kept.txt": sent_kept, "owner.txt": sent_owner})
    assert kept_only.checked is True
    assert kept_only.kept == ("kept.txt",)
    assert "owner.txt" in kept_only.ticket
    assert kept_only.tree == ""
    assert kept_only.clean is False

    # A second target branch where the owner did not touch the kept file: only kept conflicts,
    # so the merge tree keeps our version and is ready for a two-parent merge commit.
    _git(repo, "switch", "-q", "-c", "trunk-clean", base)
    _commit_file(repo, "kept.txt", "sent\n", "target clean kept")
    clean_sent = _git(repo, "rev-parse", "trunk-clean:kept.txt")
    resolved = upstream_sync.resolve_squash_conflicts(
        repo, "trunk-clean", "main", {"kept.txt": clean_sent})
    assert resolved.checked is True
    assert resolved.kept == ("kept.txt",)
    assert resolved.ticket == ()
    assert resolved.clean is True
    assert resolved.tree
    assert _git(repo, "show", f"{resolved.tree}:kept.txt") == "sent plus ours"
    assert _git(repo, "show", f"{resolved.tree}:owner.txt") == "our owner change"
    merge = upstream_sync.commit_merge(
        repo, resolved.tree, "main", "trunk-clean", "Merge target")
    parents = _git(repo, "rev-list", "--parents", "-n", "1", merge).split()
    assert len(parents) == 3

    # Target changed the file to something other than what we sent: it needs a ticket.
    _git(repo, "switch", "-q", "-c", "trunk-other", base)
    _commit_file(repo, "kept.txt", "owner rewrote it\n", "target rewrote")
    other = upstream_sync.resolve_squash_conflicts(
        repo, "trunk-other", "main", {"kept.txt": clean_sent})
    assert "kept.txt" in other.ticket


@pytest.mark.skipif(sys.platform == "win32", reason="Windows forbids CR and LF in filenames")
@pytest.mark.parametrize("kept", ["kept\r1.txt", "kept\r\n1.txt"])
def test_squash_preserves_distinct_git_paths_with_line_breaks(tmp_path, kept):
    repo = _init_git(tmp_path / "squash", "main")
    other = "kept\n1.txt"
    for name in (kept, other):
        _commit_file(repo, name, "base\n", "base")
    _git(repo, "switch", "-q", "-c", "trunk")
    _commit_file(repo, kept, "sent\n", "target squash")
    _commit_file(repo, other, "owner\n", "owner edit")
    _git(repo, "switch", "-q", "main")
    _commit_file(repo, kept, "sent plus ours\n", "later edit")
    _commit_file(repo, other, "our other edit\n", "independent edit")

    sent = {kept: _git(repo, "rev-parse", f"trunk:{kept}")}
    mixed = upstream_sync.resolve_squash_conflicts(repo, "trunk", "main", sent)
    assert mixed.conflicts == (other, kept)
    assert mixed.kept == (kept,)
    assert mixed.ticket == (other,)

    # When both target blobs were sent, the merge must restore both distinct local blobs.
    sent[other] = _git(repo, "rev-parse", f"trunk:{other}")
    resolved = upstream_sync.resolve_squash_conflicts(repo, "trunk", "main", sent)
    assert resolved.clean
    assert resolved.kept == (other, kept)
    assert resolved.ticket == ()
    assert resolved.tree == _git(repo, "rev-parse", "main^{tree}")


def test_target_moved_is_a_watcher_event_and_a_cli_choice(tmp_path):
    assert watcher.TARGET_MOVED == "target-moved"
    assert watcher.TARGET_MOVED in watcher.EVENTS
    argv = ["until", "--on", "target-moved", "--adapter", "claude",
            "--server", "http://graphban.invalid"]
    args = cli.build_parser().parse_args(argv)
    assert args.on == ["target-moved"]
    calls: list[int] = []

    class View:
        def prds(self):
            return []

    watcher.watch(
        View(), directory=tmp_path, start=lambda rec: None, every=1,
        event=watcher.TARGET_MOVED, report=lambda: None,
        targets=lambda: calls.append(1), settle=lambda: None,
    )
    assert calls == [1]


@pytest.mark.parametrize("report_fails", [False, True])
def test_target_moved_cycle_runs_the_noticing_pass(monkeypatch, tmp_path, report_fails):
    monkeypatch.setattr(watcher, "report_target_reads", lambda *a, **kw: {"ok": True})
    seen: list[tuple[Path, str]] = []

    class Client:
        def post_target_report(self, **kw):
            if report_fails:
                raise RuntimeError("report unavailable")
            return kw

    def notice(client, *, repo, directory, project_id="", log=print, on_read,
               on_look=None):
        on_read("core", {"repo": REPO, "target_repo": TARGET},
                upstream_sync.TargetReading(True, NOW.isoformat(), "read", metadata={}))
        seen.append((Path(directory), str(repo)))
        return []

    monkeypatch.setattr(upstream_sync, "notice_targets", notice)
    saved = watcher.target_report_cycle(
        Client(), repo=tmp_path, directory=tmp_path / "state", event=watcher.TARGET_MOVED)
    if report_fails:
        assert saved is None
    else:
        assert saved["target_repo"] == TARGET
    assert seen == [(tmp_path / "state", str(tmp_path))]
    saved = watcher.target_report_cycle(
        object(), repo=tmp_path, directory=tmp_path / "state", event=watcher.PRD_APPROVED)
    assert saved == {"ok": True}
    assert len(seen) == 1


def _commit_bytes(repo: Path, name: str, data: bytes, message: str) -> str:
    (repo / name).write_bytes(data)
    _git(repo, "add", "--", name)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_a_failed_fetch_of_the_integration_branch_is_a_failed_look(monkeypatch, tmp_path):
    fork, target = _two_branches(tmp_path)
    _git(fork, "remote", "set-url", "origin", str(tmp_path / "missing-origin.git"))
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))

    look = upstream_sync.look_at_target(
        fork, repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main",
    )

    assert look.failed is True
    assert look.behind is None
    assert look.conflict is None
    assert "integration" in look.detail


def test_the_integration_branch_is_fetched_from_origin_not_the_stale_local_branch(
        monkeypatch, tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = _init_git(tmp_path / "seed", "main")
    _commit_file(seed, "base.txt", "base\n", "base")
    base = _git(seed, "rev-parse", "HEAD")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")

    # The watcher's checkout still has its local main at base.
    fork = _init_git(tmp_path / "fork", "main")
    _git(fork, "remote", "add", "origin", str(origin))
    _git(fork, "fetch", "-q", "origin", "main")
    _git(fork, "reset", "-q", "--hard", base)

    target = _init_git(tmp_path / "target", "trunk")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _git(target, "reset", "-q", "--hard", base)
    _commit_file(target, "target-only.txt", "one\n", "target one")
    _commit_file(target, "target-only.txt", "two\n", "target two")
    _commit_file(target, "target-only.txt", "three\n", "target three")
    # Origin's main now takes the target's branch; the local checkout is not pulled.
    _git(target, "push", "-q", str(origin), "trunk:main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))

    look = upstream_sync.look_at_target(
        fork, repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main",
    )

    assert look.failed is False
    assert look.behind == 0
    assert look.conflict is False
    assert _git(fork, "rev-parse", "main") == base


def test_an_own_repository_is_never_fetched_or_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    setting = {
        "repo": REPO, "method": "own", "target_repo": TARGET, "target_branch": "trunk",
        "auto_merge": False, "never_sent_paths": [],
        "target_state": "unknown", "target_checked_at": None,
    }

    class Client:
        project_id = "core"

        def __init__(self):
            self.posted: list[dict] = []

        def get_contributions(self, project, *, repo=None):
            assert project == "core" and repo == REPO
            return {"contributions": [setting]}

        def post_target_report(self, **kw):
            self.posted.append(kw)
            return setting

        def get_spend_limits(self):
            return {"project_id": "core"}

    client = Client()
    reads: list[int] = []
    monkeypatch.setattr(upstream_sync, "read_target",
                        lambda *a, **kw: reads.append(1) or None)
    assert watcher.report_target_reads(
        client, repo=tmp_path, project_id="core", log=lambda _line: None) is None
    assert reads == [] and client.posted == []

    looks: list[int] = []
    monkeypatch.setattr(upstream_sync, "look_at_target",
                        lambda *a, **kw: looks.append(1))
    assert upstream_sync.notice_targets(
        client, repo=tmp_path, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None) == []
    assert looks == []


@pytest.mark.parametrize(("status", "stdout", "readable"), [
    (0, "trunk\n", True),
    (0, "", True),
    (1, "", False),
])
def test_a_target_with_no_branch_is_asked_about_at_most_once_every_thirty_minutes(
        monkeypatch, tmp_path, status, stdout, readable):
    clock = [NOW]
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: clock[0])
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    requested: list[list[str]] = []

    def gh(argv, **kw):
        assert argv[:3] == ["gh", "api", "repos/upstream/project"]
        requested.append(argv[3:])
        metadata = json.dumps({"default_branch": stdout.strip(), "archived": True})
        return subprocess.CompletedProcess(argv, status, metadata, "")

    monkeypatch.setattr(upstream_sync.subprocess, "run", gh)
    counts = []
    branches = [{"name": "trunk", "merged_count": 2}]

    def count(target_repo, *, default_branch, **kw):
        counts.append(default_branch)
        return branches

    monkeypatch.setattr(upstream_sync, "read_branch_merge_counts", count)
    looks: list[str] = []

    def look(repo_path, **kw):
        looks.append(kw["target_branch"])
        return upstream_sync.TargetLook(
            repo=REPO, target_repo=TARGET, target_branch=kw["target_branch"],
            integration_branch=kw["integration_branch"], looked_at=clock[0].isoformat(),
            failed=False, behind=1, conflict=False,
        )

    monkeypatch.setattr(upstream_sync, "look_at_target", look)

    reports = []

    class Client:
        project_id = "core"

        def post_target_report(self, **kw):
            reports.append(kw)
            return kw

        def get_contributions(self, project, *, repo=None):
            assert project == "core" and repo == REPO
            return {"contributions": [{
                "repo": REPO, "method": "fork", "target_repo": TARGET,
                "target_branch": "", "auto_merge": False, "never_sent_paths": [],
            }]}

    state = tmp_path / "target-moved"

    def cycle(minutes):
        clock[0] = NOW + timedelta(minutes=minutes)
        return watcher.target_report_cycle(
            Client(), repo=tmp_path, directory=state, event=watcher.TARGET_MOVED,
            counts_directory=tmp_path / "shared",
            log=lambda _line: None)

    first = cycle(0)
    for minutes in (1, 5, 15, 29):
        cycle(minutes)
    assert len(requested) == 1
    assert reports == [first]
    assert first == {
        "project_id": "core", "repo": REPO, "target_repo": TARGET,
        "readable": readable, "checked_at": NOW.isoformat(),
        "can_open_pr": False if readable else None,
        "branches": branches if stdout else None,
    }
    saved = upstream_sync.load_look(state, REPO, TARGET, "")
    assert saved["looked_at"] == NOW.isoformat()
    assert saved["failed"] is (not stdout)
    assert saved["behind"] == (1 if stdout else None)

    second = cycle(30)
    assert len(requested) == 2
    assert reports == [first, second]
    assert second["checked_at"] == clock[0].isoformat()
    assert looks == (["trunk", "trunk"] if stdout else [])
    assert counts == (["trunk"] if stdout else [])
    cached = upstream_sync.load_branch_counts_cache(tmp_path / "shared", TARGET)
    assert (cached is not None) == bool(stdout)


def test_a_conflicting_binary_file_keeps_our_version_when_target_has_the_sent_blob(tmp_path):
    repo = _init_git(tmp_path / "binary", "main")
    _commit_bytes(repo, "image.bin", b"\x00\xff\xfe base", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "trunk", base)
    _commit_bytes(repo, "image.bin", b"\x00\xff\xfe sent\x80", "target sent")
    sent = _git(repo, "rev-parse", "trunk:image.bin")
    _git(repo, "switch", "-q", "main")
    _commit_bytes(repo, "image.bin", b"\x00\xff\xfe sent\x80 plus ours\x81", "ours later")
    ours = _git(repo, "rev-parse", "main:image.bin")

    resolved = upstream_sync.resolve_squash_conflicts(
        repo, "trunk", "main", {"image.bin": sent})

    assert resolved.checked is True
    assert resolved.kept == ("image.bin",)
    assert resolved.ticket == ()
    assert resolved.clean is True
    assert resolved.tree
    assert _git(repo, "rev-parse", f"{resolved.tree}:image.bin") == ours


def test_a_conflicting_non_ascii_name_keeps_our_version_when_target_has_the_sent_blob(tmp_path):
    repo = _init_git(tmp_path / "unicode", "main")
    name = "naïve.txt"
    _commit_file(repo, name, "base\n", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "trunk", base)
    _commit_file(repo, name, "sent\n", "target sent")
    sent = _git(repo, "rev-parse", f"trunk:{name}")
    _git(repo, "switch", "-q", "main")
    _commit_file(repo, name, "sent plus ours\n", "ours later")
    ours = _git(repo, "rev-parse", f"main:{name}")

    resolved = upstream_sync.resolve_squash_conflicts(
        repo, "trunk", "main", {name: sent})

    assert resolved.checked is True
    assert resolved.kept == (name,)
    assert resolved.ticket == ()
    assert resolved.clean is True
    assert resolved.tree
    assert _git(repo, "rev-parse", f"{resolved.tree}:{name}") == ours


def test_a_non_ascii_conflict_stays_kept_when_git_bytes_would_be_read_as_cp1252(
        monkeypatch, tmp_path):
    """The Windows ANSI code page must not decide a `-z` path (GRPH-3561).

    `subprocess` `text=True` with no encoding decodes git's UTF-8 bytes as cp1252 there.
    Both reads that compare the path — `merge-tree -z` for the sent key, and `ls-tree -z`
    for `named != path` — go through `_git`, so this fails if either is left to the locale.
    """
    name = "naïve.txt"
    raw = name.encode("utf-8")
    blob = "cafebabe"
    tree_id = "deadbeef"
    merge_z = f"{tree_id}\0".encode() + raw + b"\0"
    listed = f"100644 blob {blob}\t".encode() + raw + b"\0"
    # A Windows checkout path is `D:/a/_temp/...`. The colon is the drive, not a
    # rev-parse spec. POSIX temps have no colon, so add a `D:` component there.
    # On Windows, joining `D:` is not a directory name: the same drive drops it
    # and a different drive replaces the whole path.
    if ":" in str(tmp_path):
        repo = tmp_path
    else:
        repo = tmp_path / "D:" / "a" / "_temp"
        repo.mkdir(parents=True)
    assert ":" in str(repo)

    def run(argv, **kw):
        args = list(argv)
        cmd = args[3] if len(args) > 3 and args[0] == "git" and args[1] == "-C" else ""
        # Skip `git -C <path> <cmd>`: the path itself contains ':' on Windows.
        tail = args[4:] if cmd else args
        def result(status: int, stdout: bytes, stderr: bytes = b""):
            if kw.get("text") or kw.get("encoding") or kw.get("errors"):
                encoding = kw.get("encoding") or "cp1252"
                errors = kw.get("errors") or "strict"
                return subprocess.CompletedProcess(
                    argv, status, stdout.decode(encoding, errors), stderr.decode(encoding, errors))
            return subprocess.CompletedProcess(argv, status, stdout, stderr)

        if cmd == "rev-parse":
            spec = next((part for part in tail if ":" in part), "")
            if spec:
                path = spec.split(":", 1)[1]
                if path == name:
                    return result(0, f"{blob}\n".encode())
                return result(1, b"", b"missing")
            return result(0, b"abc123\n")
        if cmd == "merge-tree" and "-z" in args:
            return result(1, merge_z)
        if cmd == "merge-tree":
            return result(1, f"{tree_id}\n".encode())
        if cmd == "read-tree":
            return result(0, b"")
        if cmd == "ls-tree":
            return result(0, listed)
        if cmd == "update-index":
            assert name in args
            return result(0, b"")
        if cmd == "write-tree":
            return result(0, b"written\n")
        return result(1, b"", f"unhandled {args}".encode())

    monkeypatch.setattr(upstream_sync.subprocess, "run", run)
    resolved = upstream_sync.resolve_squash_conflicts(
        repo, "theirs", "ours", {name: blob})

    assert resolved.checked is True
    assert resolved.kept == (name,)
    assert resolved.ticket == ()
    assert resolved.tree == "written"


def test_a_failed_read_of_our_version_never_removes_the_file_from_the_merge(
        monkeypatch, tmp_path):
    repo = _init_git(tmp_path / "failed-read", "main")
    _commit_file(repo, "kept.txt", "base\n", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "trunk", base)
    _commit_file(repo, "kept.txt", "sent\n", "target sent")
    sent = _git(repo, "rev-parse", "trunk:kept.txt")
    _git(repo, "switch", "-q", "main")
    _commit_file(repo, "kept.txt", "sent plus ours\n", "ours later")

    real_git = upstream_sync._git

    def failing_ls_tree(repo_path, *args, **kw):
        if args and args[0] == "ls-tree":
            return subprocess.CompletedProcess(["git", *args], 1, "", "fatal: boom")
        return real_git(repo_path, *args, **kw)

    monkeypatch.setattr(upstream_sync, "_git", failing_ls_tree)
    resolved = upstream_sync.resolve_squash_conflicts(
        repo, "trunk", "main", {"kept.txt": sent})

    assert resolved.checked is False
    assert resolved.tree == ""


def test_a_failed_remove_of_our_deleted_file_returns_no_tree(monkeypatch, tmp_path):
    repo = _init_git(tmp_path / "failed-remove", "main")
    _commit_file(repo, "gone.txt", "base\n", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "trunk", base)
    _commit_file(repo, "gone.txt", "sent\n", "target sent")
    sent = _git(repo, "rev-parse", "trunk:gone.txt")
    _git(repo, "switch", "-q", "main")
    _git(repo, "rm", "-q", "gone.txt")
    _git(repo, "commit", "-q", "-m", "ours deleted it")

    real_git = upstream_sync._git

    def failing_remove(repo_path, *args, **kw):
        if args[:2] == ("update-index", "--force-remove"):
            return subprocess.CompletedProcess(["git", *args], 1, "", "fatal: boom")
        return real_git(repo_path, *args, **kw)

    monkeypatch.setattr(upstream_sync, "_git", failing_remove)
    resolved = upstream_sync.resolve_squash_conflicts(
        repo, "trunk", "main", {"gone.txt": sent})

    assert resolved.checked is False
    assert resolved.tree == ""


def test_target_moved_starts_without_an_adapter(monkeypatch, tmp_path):
    argv = ["until", "--on", "target-moved", "--server", "http://graphban.invalid",
            "--repo", str(tmp_path)]
    args = cli.build_parser().parse_args(argv)
    args._argv = argv[1:]
    assert args.on == ["target-moved"]
    assert args.adapter == ""
    assert service_mod.watcher_refusal(
        ["target-moved"], None, "", cap_required=False) == ""
    assert "--adapter is required" in service_mod.watcher_refusal(
        ["prd-approved"], None, "", cap_required=False)

    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_watcher")
    monkeypatch.setattr(cli, "_adopt_service_key", lambda _args, key: key)
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)

    class FakeClient:
        def __init__(self, **_kw):
            pass

        def close(self):
            pass

    monkeypatch.setattr(cli, "Graphban", lambda **_kw: FakeClient())
    seen: dict = {}
    shared = tmp_path / "target-branches"
    monkeypatch.setattr(upstream_sync, "branch_counts_cache_dir", lambda: shared)
    monkeypatch.setattr(watcher, "target_report_cycle", lambda *a, **kw: seen.update(kw))

    def watch(*_a, **kw):
        kw["targets"]()

    monkeypatch.setattr(watcher, "watch", watch)
    assert cli._until(args) == 0
    assert seen["event"] == "target-moved"
    assert seen["counts_directory"] == shared
    assert seen["directory"] == tmp_path / watcher.TARGET_MOVED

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


# ---- A clean update (GRPH-3562, P170) --------------------------------------------------------

def _update_repos(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A fork with a bare `origin` and a target repository on `trunk`, sharing one base."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    fork = _init_git(tmp_path / "fork", "main")
    _commit_file(fork, "base.txt", "base\n", "base")
    _git(fork, "remote", "add", "origin", str(origin))
    base = _git(fork, "rev-parse", "HEAD")
    target = _init_git(tmp_path / "target", "trunk")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _git(target, "reset", "-q", "--hard", base)
    _commit_file(target, "target-only.txt", "one\n", "target one")
    _commit_file(fork, "fork-only.txt", "ours\n", "fork work")
    _git(fork, "push", "-q", "origin", "main")
    return fork, target, origin


class _FakeUpdatePRs:
    """In-memory GitHub PR side for clean-update tests, reading branch heads from origin."""

    def __init__(self, origin: Path):
        self.origin = Path(origin)
        self.prs: list[dict] = []
        self.proposed: list[dict] = []
        self.edits: list[dict] = []
        self.merged: list[dict] = []
        self.ci: tuple[str, str, str] | None = None
        # Non-empty: the open listing was not read. `open_prs` still returns [], which is
        # what the real function does on a failed read; `open_prs_read` says so.
        self.listing_error = ""

    def _remote_head(self, branch: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.origin), "rev-parse", "--verify", "--quiet",
             f"refs/heads/{branch}^{{commit}}"],
            capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else ""

    def open_prs(self, repo):
        if self.listing_error:
            return []
        for row in self.prs:
            if row.get("state") == "OPEN":
                head = self._remote_head(str(row.get("headRefName") or ""))
                if head:
                    row["headRefOid"] = head
        return [dict(row) for row in self.prs if row.get("state") == "OPEN"]

    def open_prs_read(self, repo):
        if self.listing_error:
            return None, self.listing_error
        return self.open_prs(repo), ""

    def closed_prs_read(self, repo, base):
        return [dict(row) for row in self.prs if row.get("state") == "CLOSED"], ""

    def propose(self, repo, branch, base, **kw):
        from gbfleet import propose as propose_mod

        url = f"https://github.com/acme/app/pull/{len(self.prs) + 1}"
        row = {
            "number": len(self.prs) + 1, "url": url, "headRefName": branch,
            "headRefOid": self._remote_head(branch), "body": str(kw.get("body") or ""),
            "baseRefName": base, "isCrossRepository": False,
            "isDraft": bool(kw.get("draft", True)), "state": "OPEN",
        }
        self.prs.append(row)
        self.proposed.append({"branch": branch, "base": base, **kw})
        return propose_mod.Proposed(branch=branch, url=url, ok=True)

    def edit(self, repo, selector, *, body="", title=""):
        self.edits.append({"selector": selector, "body": body, "title": title})
        row = next((p for p in self.prs
                    if p["url"] == selector or p["headRefName"] == selector), None)
        if row is not None:
            row["body"] = body
        return True, ""

    def view(self, repo, selector, **kw):
        for row in self.open_prs(repo):
            if row["url"] == selector:
                return row, ""
        return None, "no such PR"

    def merge_update(self, repo, selector, *, branch, base, head, item_id=""):
        from gbfleet import propose as propose_mod

        row = next((p for p in self.prs
                    if p["url"] == selector or p["headRefName"] == selector), None)
        if row is None or row.get("state") != "OPEN" or (head and row["headRefOid"] != head):
            return propose_mod.Merged(item=item_id, selector=selector, skipped=True,
                                      reason="no matching open PR")
        row["state"] = "MERGED"
        self.merged.append({"selector": selector, "head": head})
        return propose_mod.Merged(item=item_id, selector=selector, url=row["url"],
                                  commit="mergedsha", ok=True, checked=("merged",))

    def ci_rollup(self, repo, branch, **kw):
        return self.ci or ("no_checks", self.prs[-1]["headRefOid"], "")

    def install(self, monkeypatch, *, real_proposal=False, real_search=False):
        from gbfleet import propose as propose_mod

        monkeypatch.setattr(propose_mod, "open_prs", self.open_prs)
        monkeypatch.setattr(propose_mod, "open_prs_read", self.open_prs_read)
        if not real_search:
            monkeypatch.setattr(propose_mod, "closed_prs_read", self.closed_prs_read)
        monkeypatch.setattr(propose_mod, "view", self.view)
        if not real_proposal:
            monkeypatch.setattr(propose_mod, "propose", self.propose)
        monkeypatch.setattr(propose_mod, "edit_pr_body", self.edit)
        monkeypatch.setattr(propose_mod, "merge_update", self.merge_update)
        monkeypatch.setattr(propose_mod, "ci_rollup", self.ci_rollup)
        return self


def _clean_look(monkeypatch, fork: Path, target: Path, integration="main") -> upstream_sync.TargetLook:
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    return upstream_sync.look_at_target(
        fork, repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch=integration,
    )


def _fork_setting(**overrides) -> dict:
    row = {
        "repo": REPO, "method": "fork", "target_repo": TARGET,
        "target_branch": "trunk", "auto_merge": True, "never_sent_paths": [],
        "target_state": "readable", "target_checked_at": NOW.isoformat(),
    }
    row.update(overrides)
    return row


def test_a_clean_update_merges_one_pr_when_tests_pass(monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    rollup = propose_mod.ci_rollup
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    monkeypatch.setattr(propose_mod, "ci_rollup", rollup)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")

    def read_empty(repo, selector, fields):
        pr = fake.prs[0]
        assert selector == pr["url"]
        data = {"headRefOid": pr["headRefOid"], "statusCheckRollup": []}
        return subprocess.CompletedProcess([], 0, json.dumps(data), "")

    monkeypatch.setattr(propose_mod, "_pr_view", read_empty)
    look = _clean_look(monkeypatch, fork, target)
    assert look.failed is False and look.conflict is False and look.behind == 1

    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )

    assert outcome.status == upstream_sync.UPDATE_MERGED
    assert outcome.merged is True and outcome.tests_passed is True
    assert outcome.ticket == ()
    assert len(fake.prs) == 1 and fake.proposed
    pr = fake.prs[0]
    assert pr["headRefName"] == upstream_sync.update_branch_name(look.target_commit)
    assert fake.proposed[0]["draft"] is False
    assert fake.proposed[0]["base"] == "main"
    assert "exit 0" in pr["body"] and "passed" in pr["body"]
    assert fake.merged == [{"selector": pr["url"], "head": outcome.head}]
    # The update is a real two-parent merge commit carrying the target commit.
    parents = _git(fork, "rev-list", "--parents", "-n", "1", outcome.head).split()[1:]
    assert len(parents) == 2
    assert look.target_commit in parents
    assert _git(fork, "rev-parse", "refs/gbfleet/integration/main") in parents
    assert _git(origin, "rev-parse", f"refs/heads/{pr['headRefName']}") == outcome.head


def test_the_project_test_command_is_read_from_get_context():
    class Client:
        def call(self, tool, **kw):
            assert tool == "get_context"
            return {"test_command": "pytest -q"}

    assert upstream_sync.project_test_command(Client()) == "pytest -q"
    assert upstream_sync.project_test_command(None) == ""


def test_the_test_command_runs_on_the_update_commit_not_the_checkout(monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    ok, integration_ref, detail = upstream_sync.fetch_integration(fork, "main")
    assert ok, detail
    ok, target_ref, detail = upstream_sync.fetch_target(fork, TARGET, "trunk")
    assert ok, detail
    resolved = upstream_sync.resolve_squash_conflicts(fork, target_ref, integration_ref, {})
    assert resolved.clean and resolved.tree
    head = upstream_sync.commit_merge(
        fork, resolved.tree, integration_ref, target_ref, "merge")
    assert head
    marker = tmp_path / "ran.txt"
    script = tmp_path / "record.py"
    script.write_text(
        "import pathlib, subprocess, sys\n"
        "sha = subprocess.check_output(['git','rev-parse','HEAD'], text=True).strip()\n"
        "pathlib.Path(sys.argv[1]).write_text(sha)\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script}" "{marker}"'
    result = upstream_sync.run_update_tests(fork, head, command)
    assert result["ran"] is True and result["passed"] is True
    assert marker.read_text().strip() == head
    # The checkout's own branch is untouched and no temporary worktree is left behind.
    assert _git(fork, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(fork, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_the_update_test_command_cannot_see_server_keys_and_keeps_path_and_home(
        monkeypatch, tmp_path):
    fork, target, _origin = _update_repos(tmp_path)
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    ok, integration_ref, detail = upstream_sync.fetch_integration(fork, "main")
    assert ok, detail
    ok, target_ref, detail = upstream_sync.fetch_target(fork, TARGET, "trunk")
    assert ok, detail
    resolved = upstream_sync.resolve_squash_conflicts(fork, target_ref, integration_ref, {})
    assert resolved.clean and resolved.tree
    head = upstream_sync.commit_merge(
        fork, resolved.tree, integration_ref, target_ref, "merge")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    dropped = (
        "GBFLEET_API_KEY", "GBFLEET_SERVICE_NAME", "GBFLEET_SERVICE_EVERY",
        "GRAPHBAN_TOKEN", "GBAN_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN",
    )
    for name in dropped:
        monkeypatch.setenv(name, "hidden")
    monkeypatch.setenv("UPDATE_TEST_MARKER", "visible")
    script = tmp_path / "check_environment.py"
    script.write_text(
        "import os, sys\n"
        f"for name in {dropped!r}:\n"
        "    if name in os.environ:\n"
        "        print(f'unexpected variable: {name}')\n"
        "        sys.exit(1)\n"
        "if not os.getenv('PATH') or not os.getenv('HOME'):\n"
        "    sys.exit(1)\n"
        "if os.getenv('UPDATE_TEST_MARKER') != 'visible':\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script}"'
    result = upstream_sync.run_update_tests(fork, head, command)
    assert result["passed"] is True, result["detail"]


@pytest.mark.parametrize("response", [
    None, {}, {"statusCheckRollup": None}, {"statusCheckRollup": {}},
    {"statusCheckRollup": [], "statusesUnread": "commit statuses could not be read"},
    {"statusCheckRollup": [], "headRefOid": "a" * 40},
])
def test_unverified_ci_never_runs_the_local_command(monkeypatch, tmp_path, response):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    rollup = propose_mod.ci_rollup
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    monkeypatch.setattr(propose_mod, "ci_rollup", rollup)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "required_contexts", lambda *args: set())

    def read(repo, selector, fields):
        if response is None:
            return subprocess.CompletedProcess([], 1, "", "CI read failed")
        data = {"headRefOid": fake.prs[0]["headRefOid"], **response}
        return subprocess.CompletedProcess([], 0, json.dumps(data), "")

    monkeypatch.setattr(propose_mod, "_pr_view", read)
    monkeypatch.setattr(upstream_sync, "run_update_tests", lambda *a, **kw: pytest.fail(
        "a local command ran without a verified empty rollup"))
    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=_clean_look(monkeypatch, fork, target), test_command="exit 0",
        log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_WAITING_TESTS
    assert outcome.tests_passed is None and not fake.merged
    assert fake.prs[0]["state"] == "OPEN"
    assert "exit 0 passed" not in fake.prs[0]["body"]
    if response is None:
        assert "could not read repository CI" in fake.prs[0]["body"]


def test_a_clean_update_with_no_ci_and_no_test_command_waits_for_a_person(
        monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)

    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="", log=lambda _line: None,
    )

    assert outcome.status == upstream_sync.UPDATE_WAITING_PERSON
    assert outcome.waiting_for_person is True
    assert outcome.tests_passed is None and outcome.merged is False
    assert fake.merged == []
    assert len(fake.prs) == 1
    assert "no CI and no test command; waiting for a person" in fake.prs[0]["body"]


def test_an_unreadable_listing_does_not_open_a_second_update_pr(monkeypatch, tmp_path):
    """A failed open-PR read is not "no update PR". The waiting PR stays the only one."""
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON
    assert len(fake.prs) == 1
    kept = fake.prs[0]["url"]

    _commit_file(target, "target-only.txt", "three\n", "target three")
    look2 = _clean_look(monkeypatch, fork, target)
    assert look2.target_commit != look.target_commit
    fake.listing_error = "the open PR listing could not be read"
    assert fake.open_prs(fork) == []

    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look2, test_command="", log=lambda _line: None,
    )
    assert second.status == upstream_sync.UPDATE_FAILED
    assert second.merged is False
    assert "could not be read" in second.reason
    assert len(fake.prs) == 1 and len(fake.proposed) == 1
    assert fake.prs[0]["url"] == kept and fake.prs[0]["state"] == "OPEN"


def _ci_for_open_head(fake, state, failing=""):
    def rollup(_repo, _branch, **kw):
        head = fake.prs[-1]["headRefOid"] if fake.prs else ""
        return (state, head, failing)
    return rollup


def test_a_stored_test_command_does_not_merge_over_red_ci(monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    monkeypatch.setattr(propose_mod, "ci_rollup", _ci_for_open_head(fake, "red", "tests"))
    look = _clean_look(monkeypatch, fork, target)

    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )

    assert outcome.status == upstream_sync.UPDATE_TESTS_FAILED
    assert outcome.merged is False and outcome.tests_passed is False
    assert fake.merged == []
    assert "repository CI failed (tests)" in fake.prs[0]["body"]
    assert "exit 0" not in fake.prs[0]["body"]


def test_a_stored_test_command_waits_while_ci_is_pending(monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    monkeypatch.setattr(propose_mod, "ci_rollup", _ci_for_open_head(fake, "pending"))
    look = _clean_look(monkeypatch, fork, target)

    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )

    assert outcome.status == upstream_sync.UPDATE_WAITING_TESTS
    assert outcome.merged is False and outcome.tests_passed is None
    assert fake.merged == []
    assert "waiting for repository CI" in fake.prs[0]["body"]


def test_a_clean_update_test_command_failure_does_not_merge(monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)

    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 1", log=lambda _line: None,
    )

    assert outcome.status == upstream_sync.UPDATE_TESTS_FAILED
    assert outcome.tests_passed is False and outcome.merged is False
    assert fake.merged == []
    assert len(fake.prs) == 1
    assert "exit 1" in fake.prs[0]["body"] and "failed" in fake.prs[0]["body"]


@pytest.mark.parametrize("fallback", [False, True])
def test_a_restarted_watcher_continues_with_the_open_update_pr(monkeypatch, tmp_path, fallback):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    _git(fork, "push", "origin", "main:release/main")
    fake = _FakeUpdatePRs(origin).install(monkeypatch, real_proposal=True)
    look = _clean_look(monkeypatch, fork, target, "release/main")
    setting = _fork_setting(auto_merge=False)

    def gh(repo, *args, **kw):
        if args[:2] == ("pr", "create"):
            assert "--draft" not in args
            if fallback:
                return subprocess.CompletedProcess(args, 1, "", "GraphQL: API rate limit exceeded")
            branch = args[args.index("--head") + 1]
            base = args[args.index("--base") + 1]
            opened = fake.propose(repo, branch, base, draft=False)
            return subprocess.CompletedProcess(args, 0, opened.url, "")
        if args[:3] == ("api", "-X", "POST"):
            fields = dict(arg.split("=", 1) for arg in args if "=" in arg)
            opened = fake.propose(repo, fields["head"], fields["base"], draft=False)
            return subprocess.CompletedProcess(args, 0, json.dumps({"html_url": opened.url}), "")
        raise AssertionError(args)

    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "_existing", lambda *a: ("", ""))
    monkeypatch.setattr(propose_mod, "_existing_any", lambda *a: ({}, ""))
    monkeypatch.setattr(propose_mod, "_listed_checked", lambda *a: ([], ""))
    monkeypatch.setattr(propose_mod, "_gh", gh)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look, test_command="exit 0", log=lambda _line: None,
    )

    assert first.tests_passed is True and first.waiting_for_person is True
    assert second.status == upstream_sync.UPDATE_WAITING_PERSON
    assert len(fake.prs) == 1 and len(fake.proposed) == 1
    assert fake.prs[0]["baseRefName"] == "release/main"
    assert second.branch == first.branch == fake.prs[0]["headRefName"]
    assert second.head == first.head
    assert len(fake.edits) == 2


@pytest.mark.parametrize("newer", [199, 200, 1000])
def test_restart_with_many_newer_open_prs(monkeypatch, tmp_path, newer):
    """A restart must find the original update or stop before pushing a second branch."""
    from gbfleet import github_budget, propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    real_read = propose_mod.open_prs_read
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    fake.ci = ("pending", "", "")
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=_clean_look(monkeypatch, fork, target), test_command=None, log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_TESTS
    update = fake.prs[0]
    repo = {"full_name": "acme/app"}
    pulls = [
        {"number": n, "head": {"ref": f"work-{n}", "repo": repo},
         "base": {"ref": "main", "repo": repo}}
        for n in range(2, newer + 2)
    ]
    pulls.append({
        "number": update["number"], "html_url": update["url"],
        "head": {"ref": first.branch, "sha": first.head, "repo": repo},
        "base": {"ref": "main", "repo": repo},
    })
    pages = []

    def gh(_repo, *args, timeout):
        page = int(args[-1].split("&page=")[1].split("&")[0])
        pages.append(page)
        if f'If-None-Match: "p{page}"' in args:
            return subprocess.CompletedProcess(args, 1, "HTTP/2 304 Not Modified\n\n", "")
        end = page * 100
        headers = f'HTTP/2 200 OK\nETag: "p{page}"\n'
        if end < len(pulls):
            headers += 'Link: <next>; rel="next"\n'
        body = json.dumps(pulls[end - 100:end])
        return subprocess.CompletedProcess(args, 0, headers + "\n" + body, "")

    monkeypatch.setattr(propose_mod, "open_prs_read", real_read)
    monkeypatch.setattr(propose_mod, "_gh", gh)
    # A drain has already cached its bounded view of this repository.
    assert len(real_read(fork, limit=200)[0]) == 200
    pages.clear()
    _commit_file(target, "target-only.txt", "three\n", "target three")
    look = _clean_look(monkeypatch, fork, target)
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command=None, log=lambda _line: None,
    )

    assert len(fake.prs) == len(fake.proposed) == 1
    assert fake.merged == []
    if newer == 1000:
        assert pages == list(range(1, github_budget.MAX_PAGES + 1))
        assert second.status == upstream_sync.UPDATE_FAILED
        assert "incomplete" in second.reason
        branches = _git(origin, "branch", "--format=%(refname:short)").splitlines()
        assert branches == [first.branch, "main"]
        assert _git(origin, "rev-parse", first.branch) == first.head
    else:
        assert pages == list(range(1, newer // 100 + 2))
        assert second.status == upstream_sync.UPDATE_WAITING_TESTS
        assert second.branch == first.branch
        assert _git(origin, "rev-parse", first.branch) == second.head
        parents = _git(fork, "rev-list", "--parents", "-n", "1", second.head).split()[1:]
        assert set(parents) == {first.head, look.target_commit}


def test_a_clean_update_pr_takes_a_new_target_commit_and_does_not_merge_on_the_old_result(
        monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    fake.ci = ("pending", "", "")
    look = _clean_look(monkeypatch, fork, target)
    setting = _fork_setting()

    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look, test_command=None, log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_TESTS
    head1 = first.head
    assert len(fake.prs) == 1 and first.merged is False

    _commit_file(target, "target-only.txt", "three\n", "target three")
    look2 = _clean_look(monkeypatch, fork, target)
    assert look2.target_commit != look.target_commit
    # CI still reports the earlier head green: not this head's test result.
    fake.ci = ("green", head1, "")

    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look2, test_command=None, log=lambda _line: None,
    )

    assert second.status == upstream_sync.UPDATE_WAITING_TESTS
    assert second.merged is False and second.tests_passed is None
    assert second.head != head1
    assert second.branch == first.branch
    assert len(fake.prs) == 1 and len(fake.proposed) == 1
    assert fake.merged == []
    assert _git(origin, "rev-parse", f"refs/heads/{second.branch}") == second.head
    parents = _git(fork, "rev-list", "--parents", "-n", "1", second.head).split()[1:]
    assert set(parents) == {head1, look2.target_commit}
    assert "waiting for repository CI on the new head" in fake.prs[0]["body"]

    fake.ci = ("green", second.head, "")
    third = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look2, test_command=None, log=lambda _line: None,
    )
    assert third.status == upstream_sync.UPDATE_MERGED and third.merged is True
    assert len(fake.prs) == 1 and len(fake.proposed) == 1


def _no_ci_at_remote(fake):
    """Empty rollup on the update branch's current remote head, as GitHub reports it."""
    def rollup(_repo, selector, **kw):
        row = next((p for p in fake.prs if p.get("url") == selector), None)
        if row is None:
            return "unknown", "", ""
        return "no_checks", fake._remote_head(str(row.get("headRefName") or "")), ""
    return rollup


def _first_rollup_then(first, real):
    """The first `ci_rollup` of one `clean_update`, then the real rollup.

    Installed only around the second call, so the open PR's own reads stay honest.
    """
    seen = {"n": 0}

    def rollup(*args, **kwargs):
        seen["n"] += 1
        if seen["n"] == 1:
            return first
        return real(*args, **kwargs)

    return rollup


def test_no_ci_clean_update_merges_our_moved_branch_into_the_open_update_pr(
        monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    monkeypatch.setattr(propose_mod, "ci_rollup", _no_ci_at_remote(fake))
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON
    head1 = first.head

    _commit_file(fork, "fork-only.txt", "ours later\n", "our later work")
    _git(fork, "push", "-q", "origin", "main")
    main_now = _git(fork, "rev-parse", "HEAD")
    look2 = _clean_look(monkeypatch, fork, target)

    marker = tmp_path / "tested-head.txt"
    script = tmp_path / "record_head.py"
    script.write_text(
        "import pathlib, subprocess, sys\n"
        "sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
        "pathlib.Path(sys.argv[1]).write_text(sha)\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script}" "{marker}"'
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command=command, log=lambda _line: None,
    )

    assert second.status == upstream_sync.UPDATE_MERGED
    assert second.merged is True and second.tests_passed is True
    assert second.head != head1
    # The stored command ran on the new head, which carries our moved branch.
    assert marker.read_text().strip() == second.head
    parents = _git(fork, "rev-list", "--parents", "-n", "1", second.head).split()[1:]
    assert set(parents) == {head1, main_now}
    # The old update head is an ancestor of the new one: the push is not forced.
    assert upstream_sync._is_ancestor(fork, head1, second.head) is True
    assert _git(origin, "rev-parse", f"refs/heads/{second.branch}") == second.head
    assert len(fake.prs) == 1


@pytest.mark.parametrize("move_at", ["tree", "tree_after_unknown", "before_tests", "tests"])
def test_no_ci_clean_update_stops_when_integration_ref_moves(monkeypatch, tmp_path, move_at):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    rollup = _no_ci_at_remote(fake)
    monkeypatch.setattr(propose_mod, "ci_rollup", rollup)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=_clean_look(monkeypatch, fork, target),
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON
    _commit_file(fork, "fork-only.txt", "ours later\n", "our later work")
    _git(fork, "push", "-q", "origin", "main")
    main_now = _git(fork, "rev-parse", "HEAD")
    look = _clean_look(monkeypatch, fork, target)

    def move_after(action):
        def wrapped(*args, **kwargs):
            result = action(*args, **kwargs)
            _commit_file(fork, "late.txt", "late\n", "work during the update")
            _git(fork, "push", "-q", "origin", "main")
            _clean_look(monkeypatch, fork, target)
            return result
        return wrapped

    marker = tmp_path / "tested"
    with monkeypatch.context() as race:
        if move_at == "tree_after_unknown":
            race.setattr(propose_mod, "ci_rollup", _first_rollup_then(("unknown", "", ""), rollup))
        if move_at == "before_tests":
            race.setattr(propose_mod, "ci_rollup",
                         _first_rollup_then(rollup(fork, first.url), move_after(rollup)))
        elif move_at == "tests":
            race.setattr(upstream_sync, "run_update_tests", move_after(upstream_sync.run_update_tests))
        else:
            race.setattr(upstream_sync, "_merge_tree", move_after(upstream_sync._merge_tree))
        second = upstream_sync.clean_update(
            None, repo=fork, directory=tmp_path / "state",
            setting=_fork_setting(auto_merge=True), look=look,
            test_command=f'touch "{marker}"', log=lambda _line: None,
        )
    latest = _git(fork, "rev-parse", "refs/gbfleet/integration/main")
    assert latest != main_now
    assert _git(fork, "rev-parse", f"{second.head}^2") == main_now
    remote_head = _git(origin, "rev-parse", f"refs/heads/{first.branch}")
    assert marker.exists() == (move_at == "tests")
    if move_at in ("tree", "tree_after_unknown"):
        assert remote_head == first.head
    else:
        assert remote_head == second.head
    assert not fake.merged
    assert second.status == upstream_sync.UPDATE_WAITING_TESTS
    assert "moved" in second.reason

    # A fresh look can now include the late commit and test its contents.
    retry = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=_clean_look(monkeypatch, fork, target),
        test_command="test -f late.txt", log=lambda _line: None,
    )
    assert retry.status == upstream_sync.UPDATE_MERGED
    assert _git(fork, "rev-parse", f"{retry.head}^2") == latest


def test_no_ci_clean_update_our_branch_conflict_names_files_and_does_not_merge(
        monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    monkeypatch.setattr(propose_mod, "ci_rollup", _no_ci_at_remote(fake))
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON
    head1 = first.head

    _commit_file(fork, "target-only.txt", "ours too\n", "our conflicting edit")
    _git(fork, "push", "-q", "origin", "main")
    look2 = _clean_look(monkeypatch, fork, target)
    monkeypatch.setattr(upstream_sync, "run_update_tests", lambda *a, **kw: pytest.fail(
        "the stored command ran although our branch conflicts with the update"))

    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )

    assert second.status == upstream_sync.UPDATE_NEEDS_WORK
    assert second.merged is False
    assert second.ticket == ("target-only.txt",)
    assert "target-only.txt" in second.reason
    assert fake.merged == []
    assert fake.prs[0]["state"] == "OPEN"
    assert _git(origin, "rev-parse", f"refs/heads/{first.branch}") == head1


def test_ci_clean_update_does_not_refresh_the_open_pr_when_our_branch_moves(
        monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    fake.ci = ("pending", "", "")
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(), look=look, test_command="exit 0",
        log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_TESTS
    head1 = first.head

    _commit_file(fork, "fork-only.txt", "ours later\n", "our later work")
    _git(fork, "push", "-q", "origin", "main")
    look2 = _clean_look(monkeypatch, fork, target)
    monkeypatch.setattr(upstream_sync, "run_update_tests", lambda *a, **kw: pytest.fail(
        "the stored command ran in a repository with CI"))

    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(), look=look2, test_command="exit 0",
        log=lambda _line: None,
    )

    assert second.status == upstream_sync.UPDATE_WAITING_TESTS
    assert second.head == head1
    assert _git(origin, "rev-parse", f"refs/heads/{first.branch}") == head1
    assert fake.merged == []


def test_no_ci_unknown_then_no_checks_merges_our_branch_before_the_command(
        monkeypatch, tmp_path):
    """An unknown first rollup must not let a later no_checks merge the stale head.

    The command runs on the head that contains our moved branch, and that head is
    what merges (GRPH-3738).
    """
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    real = _no_ci_at_remote(fake)
    monkeypatch.setattr(propose_mod, "ci_rollup", real)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON
    head1 = first.head

    _commit_file(fork, "fork-only.txt", "ours later\n", "our later work")
    _git(fork, "push", "-q", "origin", "main")
    main_now = _git(fork, "rev-parse", "HEAD")
    look2 = _clean_look(monkeypatch, fork, target)
    monkeypatch.setattr(
        propose_mod, "ci_rollup", _first_rollup_then(("unknown", "", ""), real))

    marker = tmp_path / "tested-head.txt"
    script = tmp_path / "record_head.py"
    script.write_text(
        "import pathlib, subprocess, sys\n"
        "sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
        "pathlib.Path(sys.argv[1]).write_text(sha)\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script}" "{marker}"'
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command=command, log=lambda _line: None,
    )

    assert second.status == upstream_sync.UPDATE_MERGED
    assert second.merged is True and second.tests_passed is True
    assert second.head != head1
    assert marker.read_text().strip() == second.head
    parents = _git(fork, "rev-list", "--parents", "-n", "1", second.head).split()[1:]
    assert set(parents) == {head1, main_now}
    assert upstream_sync._is_ancestor(fork, main_now, second.head) is True
    assert upstream_sync._is_ancestor(fork, head1, second.head) is True
    assert _git(origin, "rev-parse", f"refs/heads/{second.branch}") == second.head
    assert len(fake.prs) == 1


def test_no_ci_unknown_then_no_checks_conflict_names_files_and_does_not_merge(
        monkeypatch, tmp_path):
    """Disagreeing rollups still name a conflict and do not run the stored command."""
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    real = _no_ci_at_remote(fake)
    monkeypatch.setattr(propose_mod, "ci_rollup", real)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON
    head1 = first.head

    _commit_file(fork, "target-only.txt", "ours too\n", "our conflicting edit")
    _git(fork, "push", "-q", "origin", "main")
    look2 = _clean_look(monkeypatch, fork, target)
    monkeypatch.setattr(
        propose_mod, "ci_rollup", _first_rollup_then(("unknown", "", ""), real))
    monkeypatch.setattr(upstream_sync, "run_update_tests", lambda *a, **kw: pytest.fail(
        "the stored command ran although our branch conflicts with the update"))

    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )

    assert second.status == upstream_sync.UPDATE_NEEDS_WORK
    assert second.merged is False
    assert second.ticket == ("target-only.txt",)
    assert "target-only.txt" in second.reason
    assert fake.merged == []
    assert fake.prs[0]["state"] == "OPEN"
    assert _git(origin, "rev-parse", f"refs/heads/{first.branch}") == head1


def test_pending_then_no_checks_does_not_refresh_or_run_the_stored_command(
        monkeypatch, tmp_path):
    """A CI read followed by no_checks does not push our branch or merge the stale head."""
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    fake.ci = ("pending", "", "")
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(), look=look, test_command="exit 0",
        log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_TESTS
    head1 = first.head

    _commit_file(fork, "fork-only.txt", "ours later\n", "our later work")
    _git(fork, "push", "-q", "origin", "main")
    look2 = _clean_look(monkeypatch, fork, target)
    real = _no_ci_at_remote(fake)
    monkeypatch.setattr(
        propose_mod, "ci_rollup", _first_rollup_then(("pending", "", ""), real))
    monkeypatch.setattr(upstream_sync, "run_update_tests", lambda *a, **kw: pytest.fail(
        "the stored command ran after a rollup that said the repository has CI"))

    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(), look=look2, test_command="exit 0",
        log=lambda _line: None,
    )

    assert second.status == upstream_sync.UPDATE_WAITING_TESTS
    assert second.merged is False
    assert second.head == head1
    assert _git(origin, "rev-parse", f"refs/heads/{first.branch}") == head1
    assert fake.merged == []


def test_a_squash_conflict_we_sent_is_kept_and_opens_a_clean_update(monkeypatch, tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    fork = _init_git(tmp_path / "fork", "main")
    _commit_file(fork, "kept.txt", "base\n", "base")
    _git(fork, "remote", "add", "origin", str(origin))
    base = _git(fork, "rev-parse", "HEAD")
    target = _init_git(tmp_path / "target", "trunk")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _git(target, "reset", "-q", "--hard", base)
    _commit_file(target, "kept.txt", "sent\n", "target sent")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _commit_file(fork, "kept.txt", "sent plus ours\n", "ours later")
    _git(fork, "push", "-q", "origin", "main")
    sent_blob = _git(target, "rev-parse", "trunk:kept.txt")

    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    assert look.conflict is True and look.conflict_files == ("kept.txt",)
    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, sent={"kept.txt": sent_blob}, test_command="exit 0",
        log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_MERGED
    assert outcome.ticket == ()
    assert len(fake.prs) == 1
    ours = _git(fork, "rev-parse", "main:kept.txt")
    assert _git(fork, "rev-parse", f"{outcome.head}:kept.txt") == ours


def test_a_conflict_the_owner_changed_needs_a_maintenance_ticket(monkeypatch, tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    fork = _init_git(tmp_path / "fork", "main")
    _commit_file(fork, "owner.txt", "base\n", "base")
    _git(fork, "remote", "add", "origin", str(origin))
    base = _git(fork, "rev-parse", "HEAD")
    target = _init_git(tmp_path / "target", "trunk")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _git(target, "reset", "-q", "--hard", base)
    _commit_file(target, "owner.txt", "owner changed\n", "owner change")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _commit_file(fork, "owner.txt", "ours changed\n", "our change")
    _git(fork, "push", "-q", "origin", "main")

    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, sent={"owner.txt": _git(target, "rev-parse", "HEAD~1:owner.txt")},
        test_command="exit 0", log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_NEEDS_WORK
    assert outcome.ticket == ("owner.txt",)
    assert fake.prs == []


def _outsider_update_pr(*, branch: str, cross):
    return {
        "number": 1,
        "url": "https://github.com/stranger/fork/pull/1",
        "headRefName": branch,
        "headRefOid": "",
        "body": f"take this\n\n{upstream_sync.UPDATE_MARKER}\n",
        "isDraft": False,
        "state": "OPEN",
        "baseRefName": "main",
        "isCrossRepository": cross,
    }


def _outsider_is_not_our_update(monkeypatch, tmp_path, stranger: dict):
    """The stranger's PR stays unedited, origin's integration branch stays, and ours opens."""
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    fake.ci = ("red", "", "")
    fake.prs.append(stranger)
    main_before = _git(origin, "rev-parse", "refs/heads/main")
    body_before = stranger["body"]
    look = _clean_look(monkeypatch, fork, target)

    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False),
        look=look, test_command="", log=lambda _line: None,
    )

    assert _git(origin, "rev-parse", "refs/heads/main") == main_before
    assert stranger["body"] == body_before
    assert all(edit["selector"] != stranger["url"] for edit in fake.edits)
    ours = [pr for pr in fake.prs
            if str(pr.get("headRefName") or "").startswith(upstream_sync.UPDATE_BRANCH_PREFIX)
            and pr.get("isCrossRepository") is False]
    assert len(ours) == 1
    assert outcome.branch == ours[0]["headRefName"]
    assert outcome.url == ours[0]["url"]
    assert outcome.merged is False
    assert len(fake.proposed) == 1


def test_a_cross_repository_pr_named_like_the_integration_branch_is_not_our_update(
        monkeypatch, tmp_path):
    _outsider_is_not_our_update(
        monkeypatch, tmp_path, _outsider_update_pr(branch="main", cross=True))


def test_a_cross_repository_pr_on_our_prefix_is_not_our_update(monkeypatch, tmp_path):
    _outsider_is_not_our_update(
        monkeypatch, tmp_path,
        _outsider_update_pr(branch="gbfleet/target-update-deadbeef", cross=True))


def test_a_same_repository_pr_with_the_marker_on_an_ordinary_branch_is_not_our_update(
        monkeypatch, tmp_path):
    _outsider_is_not_our_update(
        monkeypatch, tmp_path, _outsider_update_pr(branch="feature/not-an-update", cross=False))


def test_a_same_repository_update_branch_with_an_unreadable_origin_is_not_ours(
        monkeypatch, tmp_path):
    """An absent `isCrossRepository` is not false. The marker and the prefix are not enough."""
    row = _outsider_update_pr(branch="gbfleet/target-update-deadbeef", cross=False)
    row.pop("isCrossRepository")
    _outsider_is_not_our_update(monkeypatch, tmp_path, row)


def test_push_update_branch_refuses_the_integration_branch(tmp_path):
    fork, _target, origin = _update_repos(tmp_path)
    before = _git(origin, "rev-parse", "refs/heads/main")
    head = _git(fork, "rev-parse", "HEAD")
    ok, detail = upstream_sync._push_update_branch(fork, head, "main")
    assert ok is False
    assert "not an update branch" in detail
    assert _git(origin, "rev-parse", "refs/heads/main") == before


@pytest.mark.parametrize("change", [
    {"baseRefName": "main"}, {"isCrossRepository": True}, {"isCrossRepository": None},
    {"headRefName": "gbfleet/target-update-other"}, {"headRefOid": ""},
])
def test_existing_proposal_is_checked_before_any_edit_or_merge(monkeypatch, tmp_path, change):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    _git(fork, "push", "origin", "main:release/main")
    look = _clean_look(monkeypatch, fork, target, "release/main")
    fake = _FakeUpdatePRs(origin).install(monkeypatch, real_proposal=True)
    url = "https://github.com/acme/app/pull/9"
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "_existing", lambda *a: (url, ""))

    def view(repo, selector, **kw):
        branch = upstream_sync.update_branch_name(look.target_commit)
        return {
            "url": url, "baseRefName": "release/main", "headRefName": branch,
            "headRefOid": fake._remote_head(branch), "isCrossRepository": False,
            "state": "OPEN", **change,
        }, ""

    monkeypatch.setattr(propose_mod, "view", view)
    result = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0",
    )
    assert result.status == upstream_sync.UPDATE_FAILED
    assert not fake.edits and not fake.merged


def test_merge_update_merges_only_the_tested_head_with_a_merge_commit(monkeypatch):
    from gbfleet import propose as propose_mod

    good = "a" * 40
    refs = {"branch": "gbfleet/target-update-abc", "base": "release/main"}
    state = {"pr": {"url": "https://github.com/acme/app/pull/9", "state": "OPEN",
                    "headRefName": refs["branch"], "baseRefName": refs["base"],
                    "isCrossRepository": False,
                    "headRefOid": good, "isDraft": False}}
    calls: list[list[str]] = []

    def fake_gh(repo, *args, timeout=60.0):
        calls.append(list(args))
        if args[:2] == ("pr", "merge"):
            state["pr"] = {**state["pr"], "state": "MERGED",
                           "mergeCommit": {"oid": "m" * 40}}
            return subprocess.CompletedProcess(["gh", *args], 0, "", "")
        raise AssertionError(f"unexpected gh: {args}")

    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "view",
                        lambda repo, selector, **kw: (dict(state["pr"]), ""))
    monkeypatch.setattr(propose_mod, "_gh", fake_gh)
    got = propose_mod.merge_update("/repo", state["pr"]["url"], head=good, **refs)
    assert got.ok and got.commit == "m" * 40
    merge_args = next(c for c in calls if c[:2] == ["pr", "merge"])
    assert "--merge" in merge_args and "--match-head-commit" in merge_args
    assert good in merge_args and "--squash" not in merge_args

    state["pr"].update(state="OPEN", headRefOid="b" * 40)
    calls.clear()
    moved = propose_mod.merge_update("/repo", state["pr"]["url"], head=good, **refs)
    assert not moved.ok and "not the tested commit" in moved.reason
    state["pr"].update(headRefOid=good, baseRefName="main")
    assert not propose_mod.merge_update("/repo", state["pr"]["url"], head=good, **refs).ok
    state["pr"].update(baseRefName=refs["base"], isCrossRepository=True)
    assert not propose_mod.merge_update("/repo", state["pr"]["url"], head=good, **refs).ok
    assert calls == []


def test_merge_update_names_the_merge_commit_setting_when_github_forbids_it(monkeypatch):
    from gbfleet import propose as propose_mod

    head = "a" * 40
    refs = {"branch": "gbfleet/target-update-abc", "base": "release/main"}
    state = {"pr": {"url": "https://github.com/acme/app/pull/9", "state": "OPEN",
                    "headRefName": refs["branch"], "baseRefName": refs["base"],
                    "isCrossRepository": False,
                    "headRefOid": head, "isDraft": False}}

    def fake_gh(repo, *args, timeout=60.0):
        return subprocess.CompletedProcess(
            ["gh", *args], 1, "",
            "GraphQL: Merge commits are not allowed on this repository",
        )

    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "view",
                        lambda repo, selector, **kw: (dict(state["pr"]), ""))
    monkeypatch.setattr(propose_mod, "_gh", fake_gh)
    got = propose_mod.merge_update("/repo", state["pr"]["url"], head=head, **refs)
    assert not got.ok and got.skipped
    assert "Allow merge commits" in got.reason


def test_propose_opens_an_update_pr_ready_not_draft(monkeypatch):
    from gbfleet import propose as propose_mod

    calls: list[list[str]] = []

    def fake_gh(repo, *args, timeout=60.0):
        calls.append(list(args))
        if args[:2] == ("pr", "create"):
            return subprocess.CompletedProcess(
                ["gh", *args], 0, "https://github.com/acme/app/pull/10\n", "")
        raise AssertionError(f"unexpected gh: {args}")

    monkeypatch.setattr(propose_mod, "origin_refusal", lambda repo: None)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "_existing", lambda repo, branch: ("", ""))
    monkeypatch.setattr(propose_mod, "_existing_any", lambda *a, **k: ({}, ""))
    monkeypatch.setattr(propose_mod, "_listed_checked", lambda *a, **k: ([], ""))
    monkeypatch.setattr(propose_mod, "_gh", fake_gh)
    got = propose_mod.propose(
        "/repo", "gbfleet/target-update-abc", "main", title="t", body="b",
        head="a" * 40, draft=False,
    )
    assert got.ok
    assert calls == [["pr", "create", "--head", "gbfleet/target-update-abc",
                      "--base", "main", "--title", "t", "--body", "b"]]


def test_a_clean_update_recovers_after_its_pr_could_not_be_opened(monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    real_propose = fake.propose
    monkeypatch.setattr(
        propose_mod, "propose",
        lambda repo, branch, base, **kw: propose_mod.Proposed(
            branch=branch, reason="GitHub 502"),
    )
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_FAILED
    branch = upstream_sync.update_branch_name(look.target_commit)
    pushed = _git(origin, "rev-parse", f"refs/heads/{branch}")
    assert pushed == first.head and fake.prs == []

    time.sleep(1.1)
    monkeypatch.setattr(propose_mod, "propose", real_propose)
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    assert second.status == upstream_sync.UPDATE_MERGED
    assert second.head == pushed
    assert len(fake.prs) == 1 and len(fake.proposed) == 1
    assert fake.prs[0]["headRefName"] == branch
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == pushed


def test_a_watcher_stopped_between_push_and_opening_recovers_the_pushed_head(
        monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    real_propose = fake.propose

    def crash(*_a, **_kw):
        raise RuntimeError("watcher stopped")

    monkeypatch.setattr(propose_mod, "propose", crash)
    look = _clean_look(monkeypatch, fork, target)
    with pytest.raises(RuntimeError):
        upstream_sync.clean_update(
            None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
            look=look, test_command="exit 0", log=lambda _line: None,
        )
    branch = upstream_sync.update_branch_name(look.target_commit)
    pushed = _git(origin, "rev-parse", f"refs/heads/{branch}")
    assert pushed
    time.sleep(1.1)
    monkeypatch.setattr(propose_mod, "propose", real_propose)
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    assert second.status == upstream_sync.UPDATE_MERGED
    assert second.head == pushed
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == pushed
    assert len(fake.prs) == 1


def test_an_update_branch_with_unrelated_commits_is_left_alone_and_named(
        monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    branch = upstream_sync.update_branch_name(look.target_commit)
    unrelated = _git(fork, "rev-parse", "HEAD")
    _git(fork, "push", "origin", f"{unrelated}:refs/heads/{branch}")
    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_FAILED
    assert branch in outcome.reason
    assert fake.prs == [] and fake.proposed == []
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == unrelated


def test_a_person_closed_update_pr_stays_closed_and_a_new_target_opens_its_own(
        monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    real_propose = propose_mod.propose
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    fake_propose = fake.propose
    setting = _fork_setting(auto_merge=False)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    assert len(fake.prs) == 1 and first.url == fake.prs[0]["url"]
    pr = fake.prs[0]
    pr["state"] = "CLOSED"
    url, head, branch = pr["url"], first.head, first.branch
    fake.edits.clear()
    fake.merged.clear()



    def closed_view(_repo, selector, **kw):
        row = next((p for p in fake.prs if p["url"] == selector), None)
        if row is None:
            return None, "no such PR"
        return {
            "url": row["url"], "state": row["state"], "number": row["number"],
            "headRefName": row["headRefName"], "baseRefName": row["baseRefName"],
            "headRefOid": row["headRefOid"], "isCrossRepository": False,
            "isDraft": False, "body": row.get("body", ""),
        }, ""

    monkeypatch.setattr(propose_mod, "propose", real_propose)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "_existing", lambda *a: ("", ""))
    monkeypatch.setattr(
        propose_mod, "_existing_any",
        lambda *a, **k: ({"url": url, "state": "CLOSED", "number": 1, "head": head}, ""),
    )
    monkeypatch.setattr(propose_mod, "view", closed_view)
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    assert second.status == upstream_sync.UPDATE_WAITING_PERSON
    assert second.waiting_for_person is True
    assert "closed" in second.reason.lower()
    assert len(fake.prs) == 1 and fake.merged == [] and fake.edits == []

    # A newer target commit opens a new PR on its own branch; the closed one stays closed.
    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    _commit_file(target, "target-only.txt", "three\n", "target three")
    look2 = _clean_look(monkeypatch, fork, target)
    third = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=setting,
        look=look2, test_command="exit 0", log=lambda _line: None,
    )
    assert third.branch != branch
    assert len(fake.prs) == 2 and fake.prs[0]["state"] == "CLOSED"
    assert fake.prs[1]["headRefName"] == third.branch
    assert third.url == fake.prs[1]["url"]


def test_a_closed_update_pr_whose_branch_grew_to_a_newer_target_stays_declined(
        monkeypatch, tmp_path):
    """Case (1): the PR is on commit A's branch and its body names B; closing declines B."""
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON and len(fake.prs) == 1
    branch = first.branch

    _commit_file(target, "target-only.txt", "two\n", "target two")
    look2 = _clean_look(monkeypatch, fork, target)
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )
    assert second.branch == branch and second.head != first.head
    assert len(fake.prs) == 1
    assert f"- Target commit: `{look2.target_commit}`" in fake.prs[0]["body"]

    fake.prs[0]["state"] = "CLOSED"
    fake.prs[0]["headRefOid"] = second.head
    fake.merged.clear()
    third = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )
    assert third.status == upstream_sync.UPDATE_WAITING_PERSON
    assert third.waiting_for_person is True and third.url == fake.prs[0]["url"]
    assert "closed" in third.reason.lower()
    assert len(fake.prs) == 1 and fake.merged == []

    _commit_file(target, "target-only.txt", "three\n", "target three")
    look3 = _clean_look(monkeypatch, fork, target)
    fourth = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look3,
        test_command="exit 0", log=lambda _line: None,
    )
    assert fourth.branch != branch
    assert len(fake.prs) == 2 and fake.prs[0]["state"] == "CLOSED"
    assert fake.prs[1]["headRefName"] == fourth.branch


def test_a_closed_update_pr_whose_branch_was_deleted_stays_declined(monkeypatch, tmp_path):
    """Case (2): GitHub allows deleting the branch after closing the update PR."""
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON and len(fake.prs) == 1
    branch = first.branch
    _git(fork, "push", "-q", "origin", f":refs/heads/{branch}")
    assert fake._remote_head(branch) == ""

    fake.prs[0]["state"] = "CLOSED"
    fake.merged.clear()
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert second.status == upstream_sync.UPDATE_WAITING_PERSON
    assert second.waiting_for_person is True and second.url == fake.prs[0]["url"]
    assert "closed" in second.reason.lower()
    assert len(fake.prs) == 1 and fake.merged == []
    assert fake._remote_head(branch) == ""

    _commit_file(target, "target-only.txt", "three\n", "target three")
    look2 = _clean_look(monkeypatch, fork, target)
    third = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )
    assert third.branch != branch
    assert len(fake.prs) == 2 and fake.prs[0]["state"] == "CLOSED"
    assert fake.prs[1]["headRefName"] == third.branch


def test_a_closed_refreshed_update_pr_stays_declined_before_recovery_validation(
        monkeypatch, tmp_path):
    """Case (3): GRPH-3738 refreshed the open PR, then a person closed it."""
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON and len(fake.prs) == 1
    branch = first.branch

    _commit_file(fork, "fork-only.txt", "ours later\n", "our later work")
    _git(fork, "push", "-q", "origin", "main")
    main_now = _git(fork, "rev-parse", "HEAD")
    look2 = _clean_look(monkeypatch, fork, target)
    monkeypatch.setattr(propose_mod, "ci_rollup", _no_ci_at_remote(fake))
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )
    assert second.status == upstream_sync.UPDATE_WAITING_PERSON
    assert second.head != first.head and len(fake.prs) == 1
    parents = _git(fork, "rev-list", "--parents", "-n", "1", second.head).split()[1:]
    assert set(parents) == {first.head, main_now}

    fake.prs[0]["state"] = "CLOSED"
    fake.prs[0]["headRefOid"] = second.head
    fake.merged.clear()
    third = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )
    assert third.status == upstream_sync.UPDATE_WAITING_PERSON
    assert third.waiting_for_person is True and third.url == fake.prs[0]["url"]
    assert "closed" in third.reason.lower()
    assert len(fake.prs) == 1 and fake.merged == []

    _commit_file(target, "target-only.txt", "three\n", "target three")
    look3 = _clean_look(monkeypatch, fork, target)
    fourth = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look3,
        test_command="exit 0", log=lambda _line: None,
    )
    assert fourth.branch != branch
    assert len(fake.prs) == 2 and fake.prs[0]["state"] == "CLOSED"
    assert fake.prs[1]["headRefName"] == fourth.branch


def test_a_pushed_head_that_merged_our_branch_recovers_without_a_pr(monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    look = _clean_look(monkeypatch, fork, target)
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    _commit_file(fork, "fork-only.txt", "ours later\n", "our later work")
    _git(fork, "push", "-q", "origin", "main")
    main_now = _git(fork, "rev-parse", "HEAD")
    look2 = _clean_look(monkeypatch, fork, target)
    monkeypatch.setattr(propose_mod, "ci_rollup", _no_ci_at_remote(fake))
    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )
    parents = _git(fork, "rev-list", "--parents", "-n", "1", second.head).split()[1:]
    assert set(parents) == {first.head, main_now}

    # No PR was ever opened: the update branch on origin has the GRPH-3738 chain head.
    fake.prs.clear()
    fake.proposed.clear()
    fake.merged.clear()
    third = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look2,
        test_command="exit 0", log=lambda _line: None,
    )
    assert third.status == upstream_sync.UPDATE_MERGED
    assert third.head == second.head and third.branch == first.branch
    assert len(fake.prs) == 1 and fake.prs[0]["headRefName"] == first.branch


def test_closed_update_search_skips_over_a_thousand_unrelated_prs(monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    _git(fork, "push", "origin", "main:release/main")
    look = _clean_look(monkeypatch, fork, target, "release/main")
    fake = _FakeUpdatePRs(origin).install(monkeypatch, real_search=True)
    fake.prs.extend(
        {"number": n, "url": f"https://github.com/acme/app/pull/{n}", "state": "CLOSED",
         "headRefName": f"gb/work-{n}", "baseRefName": "release/main"}
        for n in range(1, 1002)
    )

    def gh(repo, *args):
        assert repo == fork
        assert args == (
            "pr", "list", "--state", "closed", "--base", "release/main",
            "--search", "head:gbfleet/target-update- is:unmerged sort:updated-desc",
            "--limit", "100", "--json",
            "number,url,state,body,headRefName,headRefOid,baseRefName,isCrossRepository",
        )
        matches = [row for row in fake.prs
                   if row["headRefName"].startswith("gbfleet/target-update-")]
        return subprocess.CompletedProcess(args, 0, json.dumps(matches[:100]), "")

    monkeypatch.setattr(propose_mod, "_gh", gh)
    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0",
    )
    assert outcome.status == upstream_sync.UPDATE_MERGED
    assert len(fake.proposed) == len(fake.merged) == 1
    assert fake.proposed[0]["base"] == "release/main"


@pytest.mark.parametrize("code, stdout, stderr", [
    (1, "[]", "GitHub 502"),
    (0, "{}", ""),
    (0, "", ""),
    (0, "invalid JSON", ""),
])
def test_an_unreadable_closed_listing_opens_nothing_and_says_so(
        monkeypatch, tmp_path, code, stdout, stderr):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch, real_search=True)
    look = _clean_look(monkeypatch, fork, target)
    monkeypatch.setattr(propose_mod, "_gh", lambda repo, *args:
                        subprocess.CompletedProcess(args, 0, "[]", ""))
    first = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=False), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert first.status == upstream_sync.UPDATE_WAITING_PERSON and len(fake.prs) == 1
    fake.prs[0]["state"] = "CLOSED"
    fake.merged.clear()
    monkeypatch.setattr(propose_mod, "_gh", lambda repo, *args:
                        subprocess.CompletedProcess(args, code, stdout, stderr))

    second = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state",
        setting=_fork_setting(auto_merge=True), look=look,
        test_command="exit 0", log=lambda _line: None,
    )
    assert second.status == upstream_sync.UPDATE_FAILED
    assert "could not be read" in second.reason
    if stderr:
        assert stderr in second.reason
    assert len(fake.prs) == 1 and len(fake.proposed) == 1 and fake.merged == []


@pytest.mark.parametrize("declined", [False, True])
def test_full_closed_update_page_requires_a_matching_decline(monkeypatch, tmp_path, declined):
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch, real_search=True)
    look = _clean_look(monkeypatch, fork, target)
    body = f"- Target commit: `{look.target_commit}`"
    rows = [
        {"number": n, "url": f"https://github.com/acme/app/pull/{n}", "state": "CLOSED",
         "baseRefName": "main", "headRefName": f"gbfleet/target-update-{n}",
         "isCrossRepository": False, "body": f"{body} (superseded)"}
        for n in range(1, 101)
    ]
    rows[0].update(body=body, isCrossRepository=True)
    rows[1].update(body=body, baseRefName="other")
    rows[2].update(body=body, state="MERGED")
    if declined:
        rows[-1]["body"] = body
    monkeypatch.setattr(propose_mod, "_gh", lambda repo, *args:
                        subprocess.CompletedProcess(args, 0, json.dumps(rows), ""))
    outcome = upstream_sync.clean_update(
        None, repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0",
    )
    if declined:
        assert outcome.status == upstream_sync.UPDATE_WAITING_PERSON
        assert outcome.url == rows[-1]["url"]
    else:
        assert outcome.status == upstream_sync.UPDATE_FAILED
        assert "incomplete" in outcome.reason
    assert not fake.proposed and not fake.merged


def test_noticing_runs_a_clean_update_for_a_new_target_commit(monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    setting = _fork_setting(test_command="exit 0")

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def post_target_report(self, **kw):
            return setting

        def post_look_report(self, **kw):
            return setting

        def call(self, tool, **kw):
            assert tool == "get_context"
            return {"gitops": {"base_branch": {"value": "main", "source": "project"}},
                    "test_command": "exit 0"}

    looks = upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert len(looks) == 1 and looks[0].failed is False
    assert len(fake.prs) == 1 and fake.merged


# ---- Each look reaches the server with fixed fields only (GRPH-3720) ------------------------

def test_a_look_payload_carries_counts_and_never_git_output_or_file_names():
    look = upstream_sync.TargetLook(
        repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main", looked_at=NOW.isoformat(), failed=False,
        behind=3007, conflict=True, conflict_files=("secret/name.txt", "other.txt"),
        target_commit="abc123", reason="",
    )
    payload = upstream_sync.look_report_payload(look)
    assert payload == {
        "repo": REPO, "target_repo": TARGET, "target_branch": "trunk",
        "looked_at": NOW.isoformat(), "failed": False, "behind": 3007,
        "conflict": True, "conflict_count": 2, "target_commit": "abc123",
        "reason": "",
    }
    failed = upstream_sync.TargetLook(
        repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main", looked_at=NOW.isoformat(), failed=True,
        detail=f"fetch failed: fatal: could not read from {SECRET}",
        reason=upstream_sync.LOOK_FAIL_TARGET_FETCH,
    )
    body = upstream_sync.look_report_payload(failed)
    assert body["failed"] is True
    assert body["behind"] is None and body["conflict"] is None
    assert body["conflict_count"] is None
    assert body["reason"] == upstream_sync.LOOK_FAIL_TARGET_FETCH
    assert SECRET not in json.dumps(body)
    assert "detail" not in body and "conflict_files" not in body


def test_a_failed_look_uses_a_fixed_reason_never_the_git_output(monkeypatch, tmp_path):
    fork, _target = _two_branches(tmp_path)
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "_target_url",
                        lambda _repo: str(tmp_path / "missing" / "target.git"))
    look = upstream_sync.look_at_target(
        fork, repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main",
    )
    assert look.failed is True
    assert look.reason == upstream_sync.LOOK_FAIL_TARGET_FETCH
    body = upstream_sync.look_report_payload(look)
    assert body["reason"] in upstream_sync.LOOK_FAIL_REASONS
    assert "missing" not in body["reason"]


def test_noticing_hands_every_look_to_the_server_reporter(monkeypatch, tmp_path):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    setting = {
        "repo": REPO, "method": "fork", "target_repo": TARGET, "target_branch": "trunk",
        "auto_merge": False, "never_sent_paths": [],
    }

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def call(self, tool, **kw):
            return {"gitops": {"base_branch": {"value": "main", "source": "project_edit"}}}

    monkeypatch.setattr(upstream_sync, "look_at_target", lambda repo_path, **kw:
                        upstream_sync.TargetLook(
                            repo=REPO, target_repo=TARGET, target_branch="trunk",
                            integration_branch="main", looked_at=NOW.isoformat(),
                            failed=False, behind=4, conflict=True,
                            conflict_files=("a.txt", "b.txt"), target_commit="deadbeef",
                        ))
    seen: list[dict] = []
    upstream_sync.notice_targets(
        Client(), repo=tmp_path, directory=tmp_path / "state", log=lambda _line: None,
        on_look=lambda project, row, look: seen.append(
            {"project": project, "repo": row["repo"],
             "payload": upstream_sync.look_report_payload(look)}),
    )
    assert len(seen) == 1
    assert seen[0]["project"] == "core"
    assert seen[0]["payload"]["behind"] == 4
    assert seen[0]["payload"]["conflict"] is True
    assert seen[0]["payload"]["conflict_count"] == 2


def test_report_update_problem_escapes_non_utf8_names_before_posting():
    """GRPH-3563: a Git path with a raw byte arrives as a lone surrogate, and the payload
    must still be encodable as UTF-8 while naming every reported file and test."""
    look = upstream_sync.TargetLook(
        repo=REPO, target_repo=TARGET, target_branch="trunk",
        integration_branch="main", looked_at=NOW.isoformat(),
        failed=False, behind=1, conflict=True,
        conflict_files=("ok.py", "bad\udcff.txt"), target_commit="a" * 40,
    )
    sent: list[dict] = []

    class Client:
        def post_update_problem(self, **kw):
            json.dumps(kw, ensure_ascii=False).encode("utf-8")
            sent.append(kw)
            return {"item": "CORE-11", "created": True}

    ticket = upstream_sync._report_update_problem(
        Client(), repo=REPO, look=look, target_commit="a" * 40,
        conflict_files=["ok.py", "bad\udcff.txt"],
        failing_tests=["t/bad\udcff.py::x"], log=lambda _line: None,
    )
    assert ticket == "CORE-11"
    assert len(sent) == 1
    assert sent[0]["conflict_files"] == ["ok.py", "bad\\xff.txt"]
    assert sent[0]["failing_tests"] == ["t/bad\\xff.py::x"]
    assert upstream_sync._visible_surrogates("other\ud800.txt") == "other\\ud800.txt"


def test_a_squash_conflict_with_no_sent_record_files_a_maintenance_ticket(
        monkeypatch, tmp_path):
    """GRPH-3563: with no row for a file, nothing was sent, so a conflict files a ticket."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    fork = _init_git(tmp_path / "fork", "main")
    _commit_file(fork, "unsent.txt", "base\n", "base")
    _git(fork, "remote", "add", "origin", str(origin))
    base = _git(fork, "rev-parse", "HEAD")
    target = _init_git(tmp_path / "target", "trunk")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _git(target, "reset", "-q", "--hard", base)
    _commit_file(target, "unsent.txt", "owner\n", "owner change")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _commit_file(fork, "unsent.txt", "ours\n", "our change")
    _git(fork, "push", "-q", "origin", "main")

    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    problems: list[dict] = []

    class Client:
        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-9", "created": True}

    look = _clean_look(monkeypatch, fork, target)
    outcome = upstream_sync.clean_update(
        Client(), repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, sent={}, test_command="exit 0", log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_NEEDS_WORK
    assert outcome.ticket == ("unsent.txt",)
    assert outcome.maintenance_ticket == "CORE-9"
    assert fake.prs == []
    assert len(problems) == 1
    assert problems[0]["target_commit"] == look.target_commit
    assert problems[0]["conflict_files"] == ["unsent.txt"]


@pytest.mark.parametrize(("output", "expected"), [
    pytest.param(
        """@pytest.mark.parametrize("value", [1,2,3,4], ids=["red - one","red - two","a] b","x FAILED y"])
____________________________ test_color[x FAILED y] ____________________________
FAILED tests/test_a.py::test_color[red - one] - assert 1 == 0
FAILED tests/test_a.py::test_color[red - two] - assert 2 == 0
FAILED tests/test_a.py::test_color[a] b] - assert 3 == 0
FAILED tests/test_a.py::test_color[x FAILED y] - assert 4 == 0
ERROR tests/test_a.py::test_setup[red - one] - ValueError: bad input
FAILED tests/test_a.py::test_color[red - one]""",
        [
            "tests/test_a.py::test_color[red - one]",
            "tests/test_a.py::test_color[red - two]",
            "tests/test_a.py::test_color[a] b]",
            "tests/test_a.py::test_color[x FAILED y]",
            "tests/test_a.py::test_setup[red - one]",
        ],
        id="pytest-summary",
    ),
    pytest.param(
        """test_color.py::test_color[red - one] FAILED                              [ 16%]
test_color.py::test_color[a] b] FAILED                                   [ 50%]
test_color.py::test_color[x FAILED y] FAILED                             [ 66%]
test_color.py::test_plain FAILED
test_color.py::test_known FAILED (unexpected pass)                        [100%]
test_color.py::test_message FAILED to connect
FAILED test_color.py::test_color[x FAILED y] - assert 4 == 0""",
        [
            "test_color.py::test_color[red - one]",
            "test_color.py::test_color[a] b]",
            "test_color.py::test_color[x FAILED y]",
            "test_color.py::test_plain",
            "test_color.py::test_known",
        ],
        id="pytest-verbose",
    ),
    pytest.param(
        """ERROR: test_err (test_u.U.test_err)
FAIL: test_fail (test_u.U.test_fail)
FAILED (failures=1, errors=1)""",
        ["test_err (test_u.U.test_err)", "test_fail (test_u.U.test_fail)"],
        id="unittest",
    ),
    pytest.param(
        "ERROR could not connect to db\nFAILED (failures=3, errors=1)",
        ["`exit 1` failed (exit 1)"],
        id="command-fallback",
    ),
])
def test_update_problem_reports_exact_test_names(
        monkeypatch, tmp_path, output, expected):
    fork, target, origin = _update_repos(tmp_path)
    _FakeUpdatePRs(origin).install(monkeypatch)
    problems: list[dict] = []

    class Client:
        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-10", "created": True}

    monkeypatch.setattr(upstream_sync, "run_update_tests", lambda *args, **kwargs: {
        "ran": True, "passed": False, "returncode": 1, "output": output, "detail": output,
    })
    outcome = upstream_sync.clean_update(
        Client(), repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=_clean_look(monkeypatch, fork, target=target), test_command="exit 1",
        log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_TESTS_FAILED
    assert len(problems) == 1
    assert problems[0]["failing_tests"] == expected


def test_a_failing_test_command_files_one_ticket_naming_each_failing_test(
        monkeypatch, tmp_path):
    fork, _target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    problems: list[dict] = []

    class Client:
        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-10", "created": True}

    # The failing summary sits past run_update_tests' stored 2000-char detail tail, and
    # an ERROR sentence that names no test is not a test name.
    script = ("import sys; "
              "[print('padding line', i) for i in range(400)]; "
              "print('ERROR could not connect to db'); "
              "print('ERROR tests/test_setup.py::test_fixture'); "
              "print('FAILED tests/test_a.py::test_one - boom'); "
              "print('FAILED tests/test_b.py::test_two'); sys.exit(1)")
    command = f'"{sys.executable}" -c "{script}"'
    look = _clean_look(monkeypatch, fork, target=_target)
    outcome = upstream_sync.clean_update(
        Client(), repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command=command, log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_TESTS_FAILED
    assert outcome.maintenance_ticket == "CORE-10"
    assert outcome.ticket == (
        "tests/test_setup.py::test_fixture",
        "tests/test_a.py::test_one", "tests/test_b.py::test_two")
    assert len(problems) == 1
    assert problems[0]["conflict_files"] == []
    assert problems[0]["failing_tests"] == [
        "tests/test_setup.py::test_fixture",
        "tests/test_a.py::test_one", "tests/test_b.py::test_two"]
    assert problems[0]["target_commit"] == look.target_commit
    assert fake.merged == []


def test_ci_rollup_keeps_its_one_name_return_and_records_every_failed_job(monkeypatch):
    from pathlib import Path

    from gbfleet import propose as propose_mod

    rollup = {"headRefOid": "a" * 40, "statusCheckRollup": [
        {"name": "Tests (linux, 3.12)", "conclusion": "FAILURE",
         "detailsUrl": "https://github.com/acme/app/actions/runs/1/job/1"},
        {"name": "Tests (windows, 3.12)", "conclusion": "FAILURE",
         "detailsUrl": "https://github.com/acme/app/actions/runs/1/job/2"},
    ]}
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(
        propose_mod, "_pr_view",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(rollup), ""))
    state, head, failing = propose_mod.ci_rollup(Path("."), "gb/x", for_update=True)
    assert state == "red" and head == "a" * 40
    assert failing == "Tests (linux, 3.12)"
    assert propose_mod.ci_rollup.failing_names == [
        "Tests (linux, 3.12)", "Tests (windows, 3.12)"]


def test_an_update_files_every_failed_ci_job_keeping_commas_in_names(monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, _target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    problems: list[dict] = []

    class Client:
        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-12", "created": True}

    def red(_repo, _branch, **kw):
        head = fake.prs[-1]["headRefOid"]
        red.failing_names = ["Tests (linux, 3.12)", "Tests (windows, 3.12)"]
        return "red", head, "Tests (linux, 3.12)"

    monkeypatch.setattr(propose_mod, "ci_rollup", red)
    look = _clean_look(monkeypatch, fork, target=_target)
    outcome = upstream_sync.clean_update(
        Client(), repo=fork, directory=tmp_path / "state", setting=_fork_setting(),
        look=look, test_command="exit 0", log=lambda _line: None,
    )
    assert outcome.status == upstream_sync.UPDATE_TESTS_FAILED
    assert problems[0]["failing_tests"] == [
        "Tests (linux, 3.12)", "Tests (windows, 3.12)"]


def _squash_conflict_repo(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    fork = _init_git(tmp_path / "fork", "main")
    _commit_file(fork, "kept.txt", "base\n", "base")
    _git(fork, "remote", "add", "origin", str(origin))
    base = _git(fork, "rev-parse", "HEAD")
    target = _init_git(tmp_path / "target", "trunk")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _git(target, "reset", "-q", "--hard", base)
    _commit_file(target, "kept.txt", "sent\n", "target sent")
    _git(target, "fetch", "-q", str(fork), "main:main")
    _commit_file(fork, "kept.txt", "sent plus ours\n", "ours later")
    _git(fork, "push", "-q", "origin", "main")
    return fork, target, _git(target, "rev-parse", "trunk:kept.txt")


@pytest.mark.parametrize("sent_known", [True, False])
def test_noticing_reads_sent_versions_before_resolving_a_squash_conflict(
        monkeypatch, tmp_path, sent_known):
    fork, target, sent_blob = _squash_conflict_repo(tmp_path)
    fake = _FakeUpdatePRs(tmp_path / "origin.git").install(monkeypatch)
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    problems: list[dict] = []
    sent_requests: list[str] = []
    setting = _fork_setting(test_command="exit 0")

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def get_sent_files(self, *, repo):
            sent_requests.append(repo)
            return {"kept.txt": ["1" * 40, sent_blob]} if sent_known else {}

        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-11", "created": True}

        def call(self, tool, **kw):
            assert tool == "get_context"
            return {"gitops": {"base_branch": {"value": "main", "source": "project"}},
                    "test_command": "exit 0"}

    looks = upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert len(looks) == 1 and looks[0].conflict is True
    assert sent_requests == [REPO]
    if sent_known:
        assert len(fake.prs) == 1 and fake.merged
        assert problems == []
    else:
        assert fake.prs == []
        assert len(problems) == 1
        assert problems[0]["conflict_files"] == ["kept.txt"]


def test_a_clean_merge_never_reads_sent_versions_and_still_opens_its_pr(
        monkeypatch, tmp_path):
    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    clock = {"now": NOW}
    look_calls = {"n": 0}
    real_look = upstream_sync.look_at_target

    def counting_look(*args, **kwargs):
        look_calls["n"] += 1
        return real_look(*args, **kwargs)

    monkeypatch.setattr(upstream_sync, "wall_now", lambda: clock["now"])
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    monkeypatch.setattr(upstream_sync, "look_at_target", counting_look)
    sent_requests: list[str] = []
    setting = _fork_setting(test_command="exit 0")

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def get_sent_files(self, *, repo):
            sent_requests.append(repo)
            raise RuntimeError("server unreachable")

        def call(self, tool, **kw):
            return {"gitops": {"base_branch": {"value": "main", "source": "project"}},
                    "test_command": "exit 0"}

    for minute in range(3):
        clock["now"] = NOW + timedelta(minutes=minute)
        upstream_sync.notice_targets(
            Client(), repo=fork, directory=tmp_path / "state", project_id="core",
            log=lambda _line: None,
        )
    assert look_calls["n"] == 1, "three passes inside the look window fetched more than once"
    assert sent_requests == [], "a clean merge does not need the sent record"
    assert len(fake.prs) == 1 and fake.merged


def test_a_conflict_with_a_failing_sent_read_files_nothing_and_throttles_the_look(
        monkeypatch, tmp_path):
    fork, target, _sent_blob = _squash_conflict_repo(tmp_path)
    _FakeUpdatePRs(tmp_path / "origin.git").install(monkeypatch)
    clock = {"now": NOW}
    look_calls = {"n": 0}
    real_look = upstream_sync.look_at_target

    def counting_look(*args, **kwargs):
        look_calls["n"] += 1
        return real_look(*args, **kwargs)

    monkeypatch.setattr(upstream_sync, "wall_now", lambda: clock["now"])
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    monkeypatch.setattr(upstream_sync, "look_at_target", counting_look)
    requests: list[str] = []
    problems: list[dict] = []
    logs: list[str] = []
    setting = _fork_setting(test_command="exit 0")

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def get_sent_files(self, *, repo):
            requests.append(repo)
            raise RuntimeError("server unreachable")

        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-13", "created": True}

        def call(self, tool, **kw):
            return {"gitops": {"base_branch": {"value": "main", "source": "project"}},
                    "test_command": "exit 0"}

    for minute in range(3):
        clock["now"] = NOW + timedelta(minutes=minute)
        upstream_sync.notice_targets(
            Client(), repo=fork, directory=tmp_path / "state", project_id="core",
            log=logs.append,
        )
    assert look_calls["n"] == 1, "three passes inside the look window fetched more than once"
    assert requests == [REPO]
    assert problems == [], "a failed sent read must file nothing"
    assert any("sent file versions could not be read" in line for line in logs)


@pytest.mark.parametrize("has_ci", [False, True])
def test_an_open_update_pr_in_conflict_files_one_ticket_with_or_without_ci(
        monkeypatch, tmp_path, has_ci):
    """GRPH-3563: a conflict between an open update PR's head and our integration branch
    files (or updates) the one maintenance ticket, with CI and without, without pushing."""
    from gbfleet import propose as propose_mod

    fork, target, origin = _update_repos(tmp_path)
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    if has_ci:
        monkeypatch.setattr(propose_mod, "ci_rollup", _ci_for_open_head(fake, "pending"))
    else:
        monkeypatch.setattr(propose_mod, "ci_rollup", _no_ci_at_remote(fake))
    clock = {"now": NOW}
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: clock["now"])
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    setting = _fork_setting(auto_merge=False)
    problems: list[dict] = []
    writes: list[dict] = []

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def get_sent_files(self, *, repo):
            return {}

        def post_update_problem(self, **kw):
            problems.append(dict(kw))
            changed = not writes or writes[-1] != kw
            if changed:
                writes.append(dict(kw))
            return {"item": "CORE-14", "created": changed, "updated": False}

        def call(self, tool, **kw):
            assert tool == "get_context"
            return {"gitops": {"base_branch": {"value": "main", "source": "project"}},
                    "test_command": "" if has_ci else "exit 0"}

    upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert len(fake.prs) == 1 and fake.prs[0]["state"] == "OPEN"
    head1 = fake.prs[0]["headRefOid"]
    assert problems == []

    _commit_file(fork, "target-only.txt", "ours too\n", "our conflicting edit")
    _git(fork, "push", "-q", "origin", "main")
    clock["now"] = NOW + timedelta(minutes=40)
    upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert len(problems) == 1
    assert problems[0]["conflict_files"] == ["target-only.txt"]
    assert problems[0]["target_commit"] == _git(target, "rev-parse", "trunk")
    assert fake.prs[0]["state"] == "OPEN"
    assert _git(origin, "rev-parse", f"refs/heads/{fake.prs[0]['headRefName']}") == head1

    # The next due look reports the same problem again; the server writes nothing new.
    clock["now"] = NOW + timedelta(minutes=80)
    upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert len(problems) == 2 and problems[1] == problems[0]
    assert len(writes) == 1
    assert fake.prs[0]["state"] == "OPEN"


def test_an_open_update_pr_conflict_keeps_files_whose_target_version_we_sent(
        monkeypatch, tmp_path):
    from gbfleet import propose as propose_mod

    fork, target, sent_blob = _squash_conflict_repo(tmp_path)
    fake = _FakeUpdatePRs(tmp_path / "origin.git").install(monkeypatch)
    monkeypatch.setattr(propose_mod, "ci_rollup", _no_ci_at_remote(fake))
    clock = {"now": NOW}
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: clock["now"])
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    setting = _fork_setting(auto_merge=False)
    problems: list[dict] = []

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def get_sent_files(self, *, repo):
            return {"kept.txt": [sent_blob]}

        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-15", "created": True}

        def call(self, tool, **kw):
            return {"gitops": {"base_branch": {"value": "main", "source": "project"}},
                    "test_command": "exit 0"}

    upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert len(fake.prs) == 1 and problems == []
    head1 = fake.prs[0]["headRefOid"]
    branch = fake.prs[0]["headRefName"]

    # Move the open update branch and our integration branch apart on the same file, so
    # the next look really conflicts there.
    _git(fork, "checkout", "-q", "-b", "edit-update", head1)
    _commit_file(fork, "kept.txt", "update branch edit\n", "edit open update branch")
    _git(fork, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    _git(fork, "checkout", "-q", "main")
    _commit_file(fork, "kept.txt", "ours later still\n", "our later edit")
    _git(fork, "push", "-q", "origin", "main")
    clock["now"] = NOW + timedelta(minutes=40)
    upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert problems == [], "a file whose target version we sent stays out of the ticket"
    assert len(fake.prs) == 1 and fake.prs[0]["state"] == "OPEN"
    head2 = _git(tmp_path / "origin.git", "rev-parse", f"refs/heads/{branch}")
    assert head2 != head1
    assert _git(tmp_path / "origin.git", "show", f"{head2}:kept.txt") == "ours later still"


@pytest.mark.parametrize("has_ci", [False, True])
def test_an_open_update_pr_conflict_only_in_sent_files_reports_or_merges_by_ci(
        monkeypatch, tmp_path, has_ci):
    """GRPH-3743: with CI, a conflict only in already-sent files waits for a person and
    names those files; without CI, our branch is merged in keeping our versions."""
    from gbfleet import propose as propose_mod

    fork, target, sent_blob = _squash_conflict_repo(tmp_path)
    origin = tmp_path / "origin.git"
    fake = _FakeUpdatePRs(origin).install(monkeypatch)
    if has_ci:
        fake.ci = ("pending", "", "")
    else:
        monkeypatch.setattr(propose_mod, "ci_rollup", _no_ci_at_remote(fake))
    clock = {"now": NOW}
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: clock["now"])
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "_target_url", lambda _repo: str(target))
    setting = _fork_setting(auto_merge=has_ci)
    problems: list[dict] = []
    logs: list[str] = []

    class Client:
        project_id = "core"

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [setting]}

        def get_sent_files(self, *, repo):
            return {"kept.txt": [sent_blob]}

        def post_update_problem(self, **kw):
            problems.append(kw)
            return {"item": "CORE-16", "created": True}

        def call(self, tool, **kw):
            return {"gitops": {"base_branch": {"value": "main", "source": "project"}},
                    "test_command": "" if has_ci else "exit 0"}

    upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=lambda _line: None,
    )
    assert len(fake.prs) == 1 and fake.prs[0]["state"] == "OPEN"
    branch = fake.prs[0]["headRefName"]
    head1 = fake.prs[0]["headRefOid"]

    # Move the open update branch and our integration branch apart on the same already-sent
    # file, so the next look conflicts there with no file needing maintenance work.
    _git(fork, "checkout", "-q", "-b", "edit-update", head1)
    _commit_file(fork, "kept.txt", "update branch edit\n", "edit open update branch")
    _git(fork, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    moved_head = _git(origin, "rev-parse", f"refs/heads/{branch}")
    _git(fork, "checkout", "-q", "main")
    _commit_file(fork, "kept.txt", "ours later still\n", "our later edit")
    _git(fork, "push", "-q", "origin", "main")
    clock["now"] = NOW + timedelta(minutes=40)
    logs.clear()
    upstream_sync.notice_targets(
        Client(), repo=fork, directory=tmp_path / "state", project_id="core",
        log=logs.append,
    )
    assert problems == [], "already-sent files must not file a maintenance ticket"
    assert len(fake.prs) == 1 and fake.prs[0]["state"] == "OPEN"
    if has_ci:
        status_lines = [line for line in logs if "watcher: update PR" in line]
        assert status_lines, "the update outcome was not logged"
        assert "waiting_for_person" in status_lines[-1]
        assert "kept.txt" in status_lines[-1]
        assert "waiting_for_person" not in fake.prs[0]["body"]
        assert "kept.txt" in fake.prs[0]["body"]
        assert "waiting for a person" in fake.prs[0]["body"]
        assert _git(origin, "rev-parse", f"refs/heads/{branch}") == moved_head
    else:
        new_head = _git(origin, "rev-parse", f"refs/heads/{branch}")
        assert new_head != moved_head
        assert _git(origin, "show", f"{new_head}:kept.txt") == "ours later still"
        assert "kept.txt" not in fake.prs[0]["body"]


def test_target_moved_cycle_posts_each_look_to_the_look_report_route(monkeypatch, tmp_path):
    monkeypatch.setattr(upstream_sync, "wall_now", lambda: NOW)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _c, _r: "main")
    monkeypatch.setattr(upstream_sync, "read_target", lambda *a, **kw: upstream_sync.TargetReading(
        True, NOW.isoformat(), "read", metadata={}))
    monkeypatch.setattr(upstream_sync, "target_capabilities", lambda *a, **kw: (None, None))
    monkeypatch.setattr(upstream_sync, "look_at_target", lambda repo_path, **kw:
                        upstream_sync.TargetLook(
                            repo=REPO, target_repo=TARGET, target_branch="trunk",
                            integration_branch="main", looked_at=NOW.isoformat(),
                            failed=False, behind=2, conflict=False, target_commit="abc123",
                        ))
    setting = {
        "repo": REPO, "method": "fork", "target_repo": TARGET, "target_branch": "trunk",
        "auto_merge": False, "never_sent_paths": [],
        "target_state": "unknown", "target_checked_at": None,
    }
    posts: list[tuple[str, dict]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if request.url.path.endswith("/contributions/sent-files"):
                return httpx.Response(200, json={"files": {}})
            assert request.url.path == "/api/projects/core/contributions"
            return httpx.Response(200, json={"contributions": [setting]})
        try:
            body = json.loads(request.content)
        except ValueError:
            # Graphban._post may use form encoding for some routes; this route is JSON.
            body = {}
        posts.append((request.url.path, body))
        return httpx.Response(200, json=setting)

    client = Graphban("http://graphban.invalid", "gbk_watcher", project_id="core",
                      transport=httpx.MockTransport(handle))
    watcher.target_report_cycle(
        client, repo=tmp_path, directory=tmp_path / "state",
        event=watcher.TARGET_MOVED, counts_directory=tmp_path / "shared",
        log=lambda _line: None,
    )
    look_posts = [entry for entry in posts
                  if entry[0] == "/api/projects/core/contributions/look-report"]
    assert len(look_posts) == 1
    assert look_posts[0][1] == {
        "repo": REPO, "target_repo": TARGET, "target_branch": "trunk",
        "looked_at": NOW.isoformat(), "failed": False, "behind": 2,
        "conflict": False, "conflict_count": 0, "target_commit": "abc123", "reason": "",
    }


def test_coloured_pytest_output_names_the_same_failing_tests_as_plain(tmp_path):
    """Real `--color=yes` output, with a parameter id holding ` - `, reads like plain output."""
    (tmp_path / "test_sample.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('v', ['a - b', 'c'])\n"
        "def test_param(v):\n    assert v == 'c'\n\n"
        "def test_plain():\n    assert 0\n"
    )

    def run(color: str) -> str:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", f"--color={color}", "-q", "--tb=no",
             "-p", "no:cacheprovider", "test_sample.py"],
            cwd=tmp_path, capture_output=True, text=True, check=False,
        )
        return done.stdout

    coloured, plain = run("yes"), run("no")
    assert "\x1b[" in coloured
    expected = ["test_sample.py::test_param[a - b]", "test_sample.py::test_plain"]
    assert upstream_sync.parse_failing_tests(plain) == expected
    assert upstream_sync.parse_failing_tests(coloured) == expected
