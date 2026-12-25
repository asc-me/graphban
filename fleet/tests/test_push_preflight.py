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

import pytest

from gbfleet import doctor, service, until
from gbfleet import worktree as wt_mod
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


# ---- GRPH-3037: one refusal is not a read-only key --------------------------------------------
#
# Seen on the box PRD drain: `push_denied (read_only_deploy_key)` and no builder for the run,
# while GitHub reported the key read_only=false and six dry runs over it right after passed.
# GitHub refuses a good key now and then. The preflight and the claim ask again, bounded.
#
# Sabotage: make `probe_push` return after its first ask (drop the loop) and
# `test_a_deploy_key_refused_once_then_accepted_spawns_the_builder` goes red: the run logs
# `push_denied` and spawns nothing. Make `_claim_remote_ref` return on a deploy-key refusal
# and `test_a_claim_refused_once_then_accepted_spawns_its_child` goes red.


@pytest.fixture(autouse=True)
def _no_real_waits(monkeypatch):
    """A test that does not pass its own sleep must not wait 13 s on a read-only key."""
    monkeypatch.setattr(wt_mod, "_pause", lambda _s: None)


def _flaky_origin(repo: Path, tmp_path: Path, deny: set[int]) -> Path:
    """`origin` whose receive-pack refuses the n-th push (1-based, counted per connection)
    as GitHub refuses a read-only deploy key when n is in `deny`, and serves it otherwise."""
    bare = _origin(repo, tmp_path, denied=False)
    counter = tmp_path / "receive-pack-count"
    script = tmp_path / "flaky-receive-pack.sh"
    cases = " ".join(str(n) for n in sorted(deny)) or "0"
    script.write_text(
        "#!/bin/sh\n"
        f"c='{counter.as_posix()}'\n"
        'n=$(cat "$c" 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > "$c"\n'
        f"for d in {cases}; do\n"
        f"  if [ \"$n\" = \"$d\" ]; then echo '{DENIED}' >&2; exit 128; fi\n"
        "done\n"
        'exec git receive-pack "$@"\n',
        encoding="utf-8", newline="\n",
    )
    script.chmod(0o755)
    _git(repo, "config", "remote.origin.receivepack", script.as_posix())
    return counter


def _asks(counter: Path) -> int:
    return int(counter.read_text().strip()) if counter.exists() else 0


def test_the_probe_asks_again_after_a_deploy_key_refusal(git_repo, tmp_path):
    counter = _flaky_origin(git_repo, tmp_path, deny={1})
    slept: list[float] = []
    probe = doctor.probe_push(git_repo, "origin", sleep=slept.append)
    assert probe.ok, probe
    assert probe.attempts == 2 and _asks(counter) == 2
    assert slept == [wt_mod.DEPLOY_KEY_RETRY_DELAYS[0]]


def test_the_probe_does_not_ask_again_for_another_refusal(monkeypatch, git_repo):
    """Only "denied to deploy key" is re-asked: a missing key is refused every time."""
    calls = []

    def once(root, remote):
        calls.append(1)
        text = "git@github.com: Permission denied (publickey)."
        return doctor.explain_push(128, text), text

    monkeypatch.setattr(doctor, "_probe_push_once", once)
    probe = doctor.probe_push(git_repo, "origin", sleep=lambda _s: None)
    assert probe.cause == doctor.PUSH_NO_CREDENTIAL and probe.attempts == 1 and calls == [1]


def test_a_deploy_key_refused_once_then_accepted_spawns_the_builder(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    _flaky_origin(git_repo, tmp_path, deny={1})
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: events.append((ev, kw)))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, workers=0)
    slept: list[float] = []
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=slept.append, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert not [ev for ev, _ in events if ev == "push_denied"], events
    assert result.spawned == 1, result.as_json()
    assert not getattr(result.wave, "push_denied", None)
    # The run's own sleep carried the wait between the two asks.
    assert wt_mod.DEPLOY_KEY_RETRY_DELAYS[0] in slept


def test_a_key_refused_on_every_ask_is_still_read_only_and_bounded(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2640 still holds: a key that really is read-only stops the drain, once."""
    _origin(git_repo, tmp_path, denied=True)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: events.append((ev, kw)))
    asked: list[int] = []
    real_once = doctor._probe_push_once
    monkeypatch.setattr(doctor, "_probe_push_once",
                        lambda *a: (asked.append(1), real_once(*a))[1])
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, workers=0)
    slept: list[float] = []
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=slept.append, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    bound = len(wt_mod.DEPLOY_KEY_RETRY_DELAYS) + 1
    assert len(asked) == bound
    assert [s for s in slept if s in wt_mod.DEPLOY_KEY_RETRY_DELAYS] == \
        list(wt_mod.DEPLOY_KEY_RETRY_DELAYS)
    denied = [kw for ev, kw in events if ev == "push_denied"]
    assert len(denied) == 1, events
    assert doctor.PUSH_READ_ONLY in denied[0]["detail"]
    assert f"asked the remote {bound} times" in denied[0]["detail"]
    assert result.spawned == 0 and result.minted == 0, result.as_json()
    assert result.wave.push_denied["attempts"] == bound


def test_a_claim_refused_once_then_accepted_spawns_its_child(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The preflight's dry run passes (push 1); the claim of the new branch name is refused
    as a read-only key (push 2) and accepted when asked again."""
    counter = _flaky_origin(git_repo, tmp_path, deny={2})
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: events.append((ev, kw)))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, workers=0)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _s: None, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert _asks(counter) >= 3
    assert not [ev for ev, _ in events if ev in ("push_denied", "spawn_failed")], events
    retried = [kw for ev, kw in events if ev == "git_remote_retry"]
    assert retried and "refused the deploy key" in retried[0]["detail"], events
    assert result.spawned == 1, result.as_json()
