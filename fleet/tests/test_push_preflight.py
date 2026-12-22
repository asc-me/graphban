"""GRPH-2640. A drain host whose push credential is read-only builds nothing, and says so.

Measured: the box's line drain logged 15 `spawn_failed` lines in a day — "Permission to
asc-me/graphban.git denied to deploy key" — one per pass for every item that needed a new
branch, while items reusing a branch went on and the drain looked alive. Doctor called the
refusal a key that is not attached, and `service install` never asked.

The fake remote here is a real one: a bare clone whose `receivepack` is a script that answers
what GitHub answers a read-only deploy key and exits 128. Fetch still works (upload-pack is
untouched), so the run resolves its base exactly as it would against GitHub.

Sabotage: drop the `push_preflight(...)` call from `until.run` and
`test_a_read_only_deploy_key_spawns_no_builder_and_says_so_once` fails: a builder is minted a
seat and spawned, and its spawn fails on the push (`spawn_failed`/`spawn_retry`) — the measured
defect — and no `push_denied` is logged.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import doctor, service, until
from gbfleet.drain_outcome import STALLED
from gbfleet.supervisor import Limits
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

DENIED = "ERROR: Permission to example/graphban.git denied to deploy key"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def _origin(repo: Path, tmp_path: Path, *, denied: bool) -> Path:
    """A bare clone of `repo` as its `origin`; with `denied`, every push is refused the way
    GitHub refuses a read-only deploy key."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "-q", "origin")
    if denied:
        script = tmp_path / "denied-receive-pack.sh"
        # LF, not the platform default. Path.write_text turns `\n` into `\r\n` on
        # Windows, and a CR on the shebang is `/bin/sh^M`, so the script never runs.
        script.write_text(
            f"#!/bin/sh\necho '{DENIED}' >&2\nexit 128\n",
            encoding="utf-8", newline="\n",
        )
        script.chmod(0o755)
        if b"\r" in script.read_bytes():
            raise AssertionError("denied receive-pack must be LF so git runs it")
        # git_connect() runs `sh -c "<receivepack> '<repo>'"` and does not quote
        # receivepack (connect.c). In that word a backslash escapes the next
        # character, so `C:\Users\...\Temp\...` becomes `C:Users...Temp...` and
        # sh never runs the script. classify_push then sees only "Could not
        # read from remote repository" and says no_credential. Writing LF,
        # above, does not change this — CI stayed red after that fix. Forward
        # slashes are not escapes. Git single-quotes the repo path, so that
        # half is left as the platform wrote it.
        receivepack = script.as_posix()
        if "\\" in receivepack:
            raise AssertionError(
                "receivepack is unquoted in sh -c; a backslash is eaten and "
                "Windows classifies the refusal as no_credential")
        _git(repo, "config", "remote.origin.receivepack", receivepack)
    return bare


def test_classify_push_names_a_read_only_deploy_key_as_its_own_case():
    status, detail = doctor.classify_push(128, DENIED + "\nfatal: Could not read from remote "
                                          "repository.")
    assert status == doctor.FAIL
    assert detail == doctor.READ_ONLY_DETAIL
    # Not the "key is not attached" sentence a missing key gets.
    missing = doctor.classify_push(128, "git@github.com: Permission denied (publickey).")
    assert missing[1] != detail and "rejected the key" in missing[1]
    marked = doctor.classify_push(
        128, "ERROR: The key you are authenticating with has been marked as read only.")
    assert marked[1] == doctor.READ_ONLY_DETAIL


def test_doctor_gives_the_write_access_remedy_for_a_read_only_key(git_repo, tmp_path):
    _origin(git_repo, tmp_path, denied=True)
    probe = doctor.probe_push(git_repo, "origin")
    assert probe.cause == doctor.PUSH_READ_ONLY and not probe.ok
    assert "Allow write access" in probe.remedy and "gh auth setup-git" in probe.remedy
    # Git's own text is never echoed: it can carry a remote URL with a credential in it.
    assert DENIED not in probe.detail and DENIED not in probe.remedy
    report = doctor.Report()
    calls = []
    real = doctor.subprocess.run

    def fake(argv, *a, **kw):
        if list(argv)[:2] == ["git", "push"]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 128, "", DENIED)
        return real(argv, *a, **kw)

    doctor.subprocess.run, saved = fake, doctor.subprocess.run
    try:
        doctor.check_push(report, git_repo)
    finally:
        doctor.subprocess.run = saved
    line = next(f for f in report.findings if f.name == "git push --dry-run")
    assert calls and line.status == doctor.FAIL
    assert line.remedy == doctor.READ_ONLY_REMEDY


def test_a_writable_remote_probes_ok_and_creates_no_branch(git_repo, tmp_path):
    bare = _origin(git_repo, tmp_path, denied=False)
    probe = doctor.probe_push(git_repo, "origin")
    assert probe.ok, probe
    assert "gbfleet/push-probe" not in _git(bare, "branch", "--list")


def test_a_read_only_deploy_key_spawns_no_builder_and_says_so_once(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    _origin(git_repo, tmp_path, denied=True)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: events.append((ev, kw)))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, workers=0)
    notices: list[dict] = []
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1), on_notice=notices.append,
    )
    # No builder was even attempted: no seat minted, no spawn that failed on the push.
    assert not [kw for ev, kw in events if ev in ("spawn_failed", "spawn_retry")], events
    assert result.minted == 0 and result.spawned == 0, result.as_json()
    denied = [kw for ev, kw in events if ev == "push_denied"]
    assert len(denied) == 1, events
    assert doctor.PUSH_READ_ONLY in denied[0]["detail"]
    assert "Allow write access" in denied[0]["detail"]
    # One notice: a stall naming the push.
    assert len(notices) == 1, notices
    assert notices[0]["outcome"] == STALLED
    assert notices[0]["open"][0]["item"] == "push"
    assert result.wave.push_denied["cause"] == doctor.PUSH_READ_ONLY


def test_a_prd_drain_posts_the_push_stall_and_not_the_items_outcome_over_it(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """A service restarts `until` every poll. Posting the items' outcome after the push stall
    would flip the server's last notice every cycle, and fire the hook every cycle."""
    _origin(git_repo, tmp_path, denied=True)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace)
    posted: list[dict] = []
    planner.post_drain_notice = lambda **p: (posted.append(p), {"changed": True})[1]
    run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1), prd="GRPH-P1",
    )
    assert [p["outcome"] for p in posted] == [STALLED], posted
    assert posted[0]["open_items"][0]["item"] == "push"


def test_the_same_run_against_a_writable_remote_spawns_the_builder(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The control: the only difference from the test above is the remote's answer."""
    _origin(git_repo, tmp_path, denied=False)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: events.append((ev, kw)))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, workers=0)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert result.spawned == 1, result.as_json()
    assert not [ev for ev, _ in events if ev == "push_denied"]


def test_a_review_only_host_does_not_probe(git_repo, tmp_path, state, scripts, monkeypatch):
    """`--max-workers 0` builds nothing, so it has nothing to push and is not stalled."""
    _origin(git_repo, tmp_path, denied=True)
    probed: list = []
    monkeypatch.setattr(doctor, "probe_push", lambda *a: probed.append(a))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace)
    run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=0),
    )
    assert probed == []


def test_service_install_prints_the_failed_push_check_before_installing(
    git_repo, tmp_path, monkeypatch,
):
    _origin(git_repo, tmp_path, denied=True)
    ok, line = service.push_check(git_repo)
    assert ok is False
    assert line.startswith("push check FAILED (read_only_deploy_key)")
    assert "Allow write access" in line

    # install: the line is reported before the unit is written, and again as a warning.
    order: list[str] = []
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path / "cfg")
    plan = service.make_plan(
        ["--repo", str(git_repo), "--adapter", "claude"], name="push-test", kind="systemd",
        binary="/usr/bin/true", path_env="/usr/bin")
    plan = plan.__class__(**{**plan.__dict__,
                             "unit_path": tmp_path / "unit" / "x.service",
                             "env_path": tmp_path / "cfg" / "x.env",
                             "log_path": tmp_path / "logs" / "x.log",
                             "err_path": tmp_path / "logs" / "x.err.log"})
    real_write = Path.write_bytes

    def write_bytes(self, data):
        if self == plan.unit_path:
            order.append("unit")
        return real_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    monkeypatch.setattr(service, "_load_systemd", lambda p: "loaded")
    monkeypatch.setattr(service, "_status_after_load",
                        lambda name, kind: service.Status(name=name, kind=kind))
    monkeypatch.setattr(service, "linger", lambda: True)
    done = service.install(plan, "gbk_" + "x" * 40, report=lambda s: order.append(s))
    assert order[0] == line and order[1] == "unit", order
    assert line in done.warnings


def test_service_push_check_says_when_there_is_no_remote(git_repo):
    ok, line = service.push_check(git_repo)
    assert ok is None and "no remote" in line
