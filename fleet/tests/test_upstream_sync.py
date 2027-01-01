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
        encoding = kw.get("encoding")
        errors = kw.get("errors") or "strict"
        if kw.get("text") and not encoding:
            encoding = "cp1252"

        def dec(payload: bytes) -> str:
            return payload.decode(encoding or "utf-8", errors=errors)

        if cmd == "rev-parse":
            spec = next((part for part in tail if ":" in part), "")
            if spec:
                path = spec.split(":", 1)[1]
                if path == name:
                    return subprocess.CompletedProcess(argv, 0, blob + "\n", "")
                return subprocess.CompletedProcess(argv, 1, "", "missing")
            return subprocess.CompletedProcess(argv, 0, "abc123\n", "")
        if cmd == "merge-tree" and "-z" in args:
            return subprocess.CompletedProcess(argv, 1, dec(merge_z), "")
        if cmd == "merge-tree":
            return subprocess.CompletedProcess(argv, 1, tree_id + "\n", "")
        if cmd == "read-tree":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if cmd == "ls-tree":
            return subprocess.CompletedProcess(argv, 0, dec(listed), "")
        if cmd == "update-index":
            assert name in args
            return subprocess.CompletedProcess(argv, 0, "", "")
        if cmd == "write-tree":
            return subprocess.CompletedProcess(argv, 0, "written\n", "")
        return subprocess.CompletedProcess(argv, 1, "", f"unhandled {args}")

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
