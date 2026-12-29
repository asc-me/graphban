"""Starting a child on a server-issued seat, and ending it.

Real processes throughout. The failures that matter here — a full pipe wedging a child,
a kill that leaves the vendor's helper processes running, a child that runs forever
without ever registering — are all things a mock would happily pretend did not exist.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gbfleet import seat as seat_mod
from gbfleet.seat import INSTRUCTION, Seat, WouldDeclareParentage, instruction_for
from gbfleet.spawn import (
    Child,
    Launch,
    LaunchFailed,
    Reason,
    await_registration,
    spawn,
    stop,
)
from gbfleet.worktree import create
from conftest import pid_alive as _alive  # noqa: E402
from gbfleet.hostos import is_owner_only, spawn_kwargs  # noqa: E402

SEAT = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="gbk_test")


def _launch(scripts: dict, which: str, seat_path: Path, adapter: str = "fake") -> Launch:
    return Launch(
        adapter=adapter,
        argv=[str(scripts["python"]), str(scripts[which])],
        seat_path=seat_path,
        config=SEAT.mcp_config(),
        instruction=instruction_for(SEAT, Path("/tmp/wt"), "gb/w-1"),
    )




def _roster(*agents: dict):
    return lambda: {"agents": list(agents)}


# --- the seat -------------------------------------------------------------------


def test_the_seat_config_is_written_private(tmp_path: Path):
    path = seat_mod.write(tmp_path / "mcp.json", SEAT.mcp_config())
    assert is_owner_only(path)

    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["mcpServers"]["graphban"]["headers"]["X-API-Key"] == "gbk_test"
    assert config["mcpServers"]["graphban"]["url"] == "https://gb.invalid/api/mcp"


def test_an_existing_seat_file_is_tightened_not_inherited(tmp_path: Path):
    path = tmp_path / "mcp.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o644)
    seat_mod.write(path, SEAT.mcp_config())
    assert is_owner_only(path)


@pytest.mark.parametrize(
    "config",
    [
        {"parent_agent_id": "GRPH-A1"},
        {"mcpServers": {"graphban": {"parent_agent_id": "GRPH-A1"}}},
        {"a": [{"b": {"parentAgentId": "GRPH-A1"}}]},
    ],
)
def test_a_config_that_declares_parentage_is_refused_at_any_depth(tmp_path: Path, config):
    """D-b. Nothing the supervisor hands a child may make it claim a parent — a spawned
    child is a separate process, and `independent()` treats siblings under one parent as
    one call tree."""
    with pytest.raises(WouldDeclareParentage):
        seat_mod.write(tmp_path / "mcp.json", config)
    assert not (tmp_path / "mcp.json").exists()


def test_the_child_is_told_it_has_no_parent():
    """The supervisor's half of D-b, and it has to be explicit.

    `register_agent`'s own schema describes `parent_agent_id` as "Set if you are a
    SUBAGENT: who spawned you" — and a child launched by a supervisor has an obvious,
    wrong answer to that. Saying nothing would leave the schema's invitation standing.
    """
    worktree = Path("/repo/wt-1")
    text = instruction_for(SEAT, worktree, "gb/wave-1-grph-a1")
    assert "parent_agent_id" in text and "Do NOT set" in text
    assert "WORKER-7F3K" in text
    # `str(Path(...))` is `\\repo\\wt-1` on Windows, so the literal cannot be asserted —
    # what matters is that the child is told WHICH worktree, not how the host spells it.
    assert repr(str(worktree)).strip("'\"") in text or str(worktree) in text
    assert "gb/wave-1-grph-a1" in text
    # D-c: exit on empty is the normal end of a run.
    assert "wait_seconds=0" in text and "EXIT" in text
    # P30 D3: vendor children are taught the collision-safe claim, not claim_next.
    assert "claim_cluster" in text
    assert "Do not call claim_next" in text


def test_removing_a_seat_says_whether_there_was_one(tmp_path: Path):
    path = tmp_path / "mcp.json"
    assert seat_mod.remove(path) is False
    seat_mod.write(path, SEAT.mcp_config())
    assert seat_mod.remove(path) is True
    assert not path.exists()


# --- launching ------------------------------------------------------------------


def _await_lines(log_dir: Path, count: int, timeout: float = 20.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lines = (log_dir / "stdout.log").read_text(errors="replace").splitlines()
        if len(lines) >= count:
            return lines
        time.sleep(0.05)
    raise AssertionError(f"child produced {count} lines of stdout in time")  # pragma: no cover


def test_spawn_starts_the_child_in_its_own_worktree_with_its_own_environment(
    git_repo: Path, tmp_path: Path, scripts, log_dir: Path
):
    """The child reports its own cwd rather than the test reading /proc.

    D-k claims exactly one confinement and no more: the child's cwd is its own
    worktree, so a bad worker cannot reach another's files. That is the claim, so it is
    the child's answer that has to be checked — and /proc does not exist on macOS,
    where the obvious version compares a value against itself and cannot fail.
    """
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    launch = _launch(scripts, "says_where_it_is", wt.path / ".cursor" / "mcp.json")
    launch = Launch(**{**launch.__dict__, "env": {"GBFLEET_PROBE": "handed-through"}})
    child = spawn(launch, wt.path, wt.branch, log_dir)
    try:
        cwd, probe = _await_lines(log_dir, 2)[:2]
        assert Path(cwd).resolve() == wt.path.resolve()
        assert probe == "handed-through"
        assert child.seat_path.exists()
        assert child.worktree == wt.path
    finally:
        stop(child, Reason.SHUTDOWN)


def test_spawn_gives_each_child_a_unique_marker_it_and_its_helpers_inherit(
    git_repo: Path, tmp_path: Path, scripts, log_dir: Path
):
    """GRPH-3294: the proof the worktree sweep stops processes on. Unique per child,
    recorded on the Child for the roster, and inherited by what the child starts —
    the sweep reads it back out of a leaked process's environment."""
    probe = tmp_path / "probe_marker.py"
    probe.write_text(
        "import os, subprocess, sys\n"
        "print(os.environ.get('GBFLEET_CHILD_MARKER', ''), flush=True)\n"
        "helper = subprocess.Popen([sys.executable, '-c',\n"
        "    'import os; print(os.environ.get(\"GBFLEET_CHILD_MARKER\", \"\"))'],\n"
        "    stdout=subprocess.PIPE, text=True)\n"
        "print(helper.communicate()[0].strip(), flush=True)\n",
        encoding="utf-8",
    )
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    launch = Launch(
        adapter="fake", argv=[str(scripts["python"]), str(probe)],
        seat_path=wt.path / ".cursor" / "mcp.json",
        config=SEAT.mcp_config(),
        instruction=instruction_for(SEAT, wt.path, "gb/w-1"),
    )
    first = spawn(launch, wt.path, "gb/w-1", log_dir / "a")
    second = spawn(launch, wt.path, "gb/w-2", log_dir / "b")
    try:
        assert first.marker and second.marker
        assert first.marker != second.marker, "two children shared one marker"
        a_lines = _await_lines(log_dir / "a", 2)
        b_lines = _await_lines(log_dir / "b", 2)
        assert a_lines[0] == first.marker, "the child did not receive its marker"
        assert a_lines[1] == first.marker, "the child's helper did not inherit the marker"
        assert b_lines[0] == second.marker
        assert b_lines[1] == second.marker
    finally:
        stop(first, Reason.SHUTDOWN)
        stop(second, Reason.SHUTDOWN)


def test_a_binary_that_does_not_exist_names_the_adapter(tmp_path: Path, log_dir: Path):
    launch = Launch(
        adapter="cursor-agent",
        argv=[str(tmp_path / "not-a-thing")],
        seat_path=tmp_path / "mcp.json",
        config=SEAT.mcp_config(),
        instruction="",
    )
    with pytest.raises(LaunchFailed) as exc:
        spawn(launch, tmp_path, "gb/w", log_dir)
    assert "cursor-agent" in str(exc.value)


def test_a_chatty_child_does_not_wedge_on_a_full_pipe(tmp_path: Path, scripts, log_dir: Path):
    """A pipe nobody drains blocks the writer at ~64KB.

    The child here writes a megabyte to stderr and then keeps going. On pipes it would
    stop at the buffer and sit there forever, looking exactly like a child thinking hard
    about something — and `await_registration` would eventually kill it and blame the
    adapter for a fault the supervisor caused.
    """
    child = spawn(_launch(scripts, "very_chatty", tmp_path / "mcp.json"), tmp_path, "gb/w", log_dir)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if "still here" in (log_dir / "stdout.log").read_text(errors="replace"):
                break
            time.sleep(0.1)
        else:  # pragma: no cover
            pytest.fail("child never got past writing to stderr — it wedged")

        assert child.running
        assert (log_dir / "stderr.log").stat().st_size >= 1_000_000
    finally:
        stop(child, Reason.SHUTDOWN)


# --- registration ---------------------------------------------------------------


def test_registration_is_matched_on_the_worktree_and_timed(
    git_repo: Path, tmp_path: Path, scripts, log_dir: Path
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    child = spawn(_launch(scripts, "sleeper", tmp_path / "mcp.json"), wt.path, wt.branch, log_dir)
    try:
        agent = await_registration(
            child,
            _roster(
                {"id": "GRPH-A9", "worktree": "/somebody/else"},
                {"id": "GRPH-A1", "worktree": str(wt.path)},
            ),
        )
        assert agent["id"] == "GRPH-A1"
        assert child.agent_id == "GRPH-A1"
        assert child.registration_latency is not None and child.registration_latency >= 0
    finally:
        stop(child, Reason.SHUTDOWN)


def test_a_child_that_dies_before_registering_names_the_adapter_and_its_stderr(
    tmp_path: Path, scripts, log_dir: Path
):
    """D-a: the planner must be able to tell *your adapter is broken* from *the
    supervisor is gone*, so the failure carries the adapter, the exit code and what the
    child actually said."""
    child = spawn(
        _launch(scripts, "exits_badly", tmp_path / "mcp.json", adapter="codex"),
        tmp_path,
        "gb/w",
        log_dir,
    )
    with pytest.raises(LaunchFailed) as exc:
        await_registration(child, _roster(), window=10, poll=0.05)

    message = str(exc.value)
    assert "codex" in message
    assert "3" in message
    assert "adapter blew up" in message


class _PollClock:
    """A clock that advances only when `await_registration` polls (GRPH-2586).

    The deadline used to be read off the wall clock, and a runner under `pytest -n auto`
    that descheduled this process for more than the 0.2s window before the first check
    saw the loop give up (correctly) without ever sleeping — "never actually polled".
    Here time is what the loop slept, so a slow start cannot spend the window.

    Two bounds turn a broken loop into a failure instead of a hang:
    - `sleep` refuses a hundred-and-first poll: deleting the deadline check otherwise
      polls forever, and a hanging test is not a failing test.
    - `now` refuses a thousand reads with no poll between them: a loop that never sleeps
      never advances this clock, so it would otherwise spin forever too.
    """

    def __init__(self, start: float) -> None:
        self.at = start
        self.slept: list[float] = []
        self._reads_since_sleep = 0

    def now(self) -> float:
        self._reads_since_sleep += 1
        if self._reads_since_sleep > 1000:
            raise AssertionError(
                "await_registration read the clock 1000 times without polling — "
                "the loop is spinning instead of sleeping between roster reads"
            )
        return self.at

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if len(self.slept) > 100:
            raise AssertionError(
                "await_registration polled 100 times without giving up — "
                "the registration deadline is not being enforced"
            )
        self._reads_since_sleep = 0
        self.at += seconds


def _never_registers(tmp_path: Path, scripts, log_dir: Path, *, delay: float = 0.0) -> None:
    """The silent drop. A process that runs, burns money and produces nothing, while the
    roster simply shows one agent fewer than expected.

    `delay` is real time spent between the spawn and the call — what a descheduled CI
    worker does to the test — and must not change the outcome."""
    child = spawn(
        _launch(scripts, "sleeper", tmp_path / "mcp.json", adapter="grok"), tmp_path, "gb/w", log_dir
    )
    clock = _PollClock(child.started_at)
    if delay:
        time.sleep(delay)

    with pytest.raises(LaunchFailed) as exc:
        await_registration(
            child, _roster(), window=0.2, poll=0.05, sleep=clock.sleep, clock=clock.now
        )

    assert "grok" in str(exc.value)
    assert child.stopped_because is Reason.NEVER_REGISTERED
    assert not child.running
    assert clock.slept, "never actually polled"
    # The window is 0.2s of polls at 0.05s: it gave up after about four (five when the float
    # sum lands a hair short of the deadline), not on the first or the hundredth.
    assert 4 <= len(clock.slept) <= 5, clock.slept


def test_a_child_that_never_registers_is_killed_inside_the_window(
    tmp_path: Path, scripts, log_dir: Path
):
    _never_registers(tmp_path, scripts, log_dir)


def test_a_slow_start_does_not_spend_the_registration_window(
    tmp_path: Path, scripts, log_dir: Path
):
    """GRPH-2586: descheduled for longer than the whole window before the loop starts,
    and the loop still polls its way to the deadline."""
    _never_registers(tmp_path, scripts, log_dir, delay=0.3)


def test_the_window_is_seconds_not_the_seats_thirty_minutes():
    from gbfleet.spawn import REGISTRATION_WINDOW

    assert REGISTRATION_WINDOW <= 300, (
        "a registration window near the seat's 30-minute TTL cannot tell a broken "
        "adapter from a slow start, which is the one thing it exists to do"
    )


# --- stopping -------------------------------------------------------------------


def test_stop_is_gentle_first(tmp_path: Path, scripts, log_dir: Path):
    """The child has to be able to TELL which signal it got.

    A sabotage that sent SIGKILL first survived the earlier version of this test,
    because a plain sleeper dies to both signals and `escalated` stays False either
    way. The assertion was about the supervisor's bookkeeping when it needed to be
    about what the child received — a vendor CLI that is killed outright loses whatever
    it was flushing.
    """
    marker = tmp_path / "signal-seen"
    launch = Launch(
        adapter="fake",
        argv=[str(scripts["python"]), str(scripts["notes_sigterm"]), str(marker)],
        seat_path=tmp_path / "mcp.json",
        config=SEAT.mcp_config(),
        instruction="",
    )
    child = spawn(launch, tmp_path, "gb/w", log_dir)
    _await_lines(log_dir, 1)

    result = stop(child, Reason.ASKED, grace=10)

    assert result.escalated is False
    assert result.reason is Reason.ASKED
    assert not child.running
    assert result.exit_code == 0, "the child did not get to exit on its own terms"
    assert marker.read_text(encoding="utf-8") == "sigterm", (
        "the child was killed outright rather than asked to stop"
    )


def test_a_child_that_ignores_sigterm_is_killed(tmp_path: Path, scripts, log_dir: Path):
    child = spawn(_launch(scripts, "ignores_sigterm", tmp_path / "mcp.json"), tmp_path, "gb/w", log_dir)
    deadline = time.monotonic() + 20
    while "ready" not in (log_dir / "stdout.log").read_text(errors="replace"):
        assert time.monotonic() < deadline, "child never started"  # pragma: no cover
        time.sleep(0.05)

    result = stop(child, Reason.SCALED_DOWN, grace=1)
    assert result.escalated is True
    assert not child.running


def test_stopping_a_child_takes_its_helpers_with_it(tmp_path: Path, scripts, log_dir: Path):
    """Signals go to the process GROUP.

    A vendor CLI spawning its own helpers is the normal case, and killing only the
    leader leaves them running — still holding a seat, still doing work nobody is
    watching, and invisible to a supervisor that thinks it stopped them.
    """
    child = spawn(_launch(scripts, "spawns_a_helper", tmp_path / "mcp.json"), tmp_path, "gb/w", log_dir)
    deadline = time.monotonic() + 20
    helper = ""
    while not helper:
        assert time.monotonic() < deadline, "helper pid never appeared"  # pragma: no cover
        helper = (log_dir / "stdout.log").read_text(errors="replace").strip()
        time.sleep(0.05)
    helper_pid = int(helper.splitlines()[0])
    assert _alive(helper_pid)

    stop(child, Reason.SHUTDOWN, grace=2)

    deadline = time.monotonic() + 10
    while _alive(helper_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(helper_pid), f"helper {helper_pid} survived its parent being stopped"


def test_stopping_cleans_up_nothing(git_repo: Path, tmp_path: Path, scripts, log_dir: Path):
    """Every path into `stop` is a path where something already went sideways, and
    tidying at that moment is how uncommitted work disappears. Salvage happens at reap."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "unfinished.py").write_text("half a thought\n", encoding="utf-8")
    seat_path = wt.path / ".cursor" / "mcp.json"
    child = spawn(_launch(scripts, "sleeper", seat_path), wt.path, wt.branch, log_dir)

    stop(child, Reason.LEASE_LAPSED)

    assert seat_path.exists(), "stop removed the seat file"
    assert wt.path.exists(), "stop removed the worktree"
    assert (wt.path / "unfinished.py").read_text(encoding="utf-8") == "half a thought\n"


def test_stopping_something_already_gone_is_not_an_error(tmp_path: Path, scripts, log_dir: Path):
    """A worker exiting on empty is the normal end of its life (D-c), so the supervisor
    will routinely try to stop something that already left."""
    child = spawn(_launch(scripts, "exits_badly", tmp_path / "mcp.json"), tmp_path, "gb/w", log_dir)
    child.process.wait(timeout=20)

    result = stop(child, Reason.SHUTDOWN)
    assert result.exit_code == 3
    assert result.escalated is False


def test_fleet_idle_is_not_a_reason_to_kill():
    """D-d lists exactly four. The worker exits itself on empty per D-c, and two things
    owning one transition is how they come to disagree about it."""
    values = {r.value for r in Reason}
    assert "fleet_idle" not in values
    assert {"asked", "lease_lapsed", "scaled_down", "shutdown"} <= values


SUPERVISOR = """
import sys, time
from pathlib import Path
from gbfleet.spawn import Launch, Reason, spawn, stop

worktree, log_dir, script, python = (Path(p) for p in sys.argv[1:5])
child = spawn(
    Launch(
        adapter="fake",
        argv=[str(python), str(script)],
        seat_path=worktree / "mcp.json",
        config={"mcpServers": {}},
        instruction="",
    ),
    worktree,
    "gb/w",
    log_dir,
)
result = stop(child, Reason.SHUTDOWN, grace=5)
print(f"supervisor survived; child exit={result.exit_code}", flush=True)
"""


def test_stopping_a_child_does_not_kill_the_supervisor(tmp_path: Path, scripts, log_dir: Path):
    """`stop` signals a process GROUP, so which group the child is in decides who dies.

    Without `start_new_session=True` the child inherits the supervisor's process group,
    and `killpg` reaches the supervisor, its other children, and whatever launched it.
    Found the hard way: two sabotage runs died with no output at all before I worked out
    that the mutation had killed the harness running it.

    The supervisor under test gets its own session so THIS test is never in the blast
    radius — the point is to observe a suicide, not to share in one.
    """
    supervisor = tmp_path / "supervisor.py"
    supervisor.write_text(SUPERVISOR, encoding="utf-8")

    result = subprocess.run(
        [
            str(scripts["python"]),
            str(supervisor),
            str(tmp_path),
            str(log_dir),
            str(scripts["sleeper"]),
            str(scripts["python"]),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        **spawn_kwargs(),
    )

    assert result.returncode == 0, (
        "the supervisor did not survive stopping its own child "
        f"(returncode {result.returncode}, negative means it was signalled)\n{result.stderr}"
    )
    assert "supervisor survived" in result.stdout


def test_a_child_that_registered_and_exited_at_once_is_not_called_broken(
    git_repo: Path, tmp_path: Path, scripts, log_dir: Path
):
    """The defect the acceptance walk found on its third step.

    D-c says exiting on empty is the NORMAL end of a worker's life: it claims with
    `wait_seconds=0`, works what it got, and leaves. A fast one — register, find nothing,
    exit — can be gone before the supervisor's first poll. Checking liveness before the
    roster reported that child as `exited 0 before registering`, which sends the operator
    to look at the vendor for a fault that never happened.

    No mock caught it: mocked children sleep, and mocked rosters always answer.
    """
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    child = spawn(
        _launch(scripts, "exits_immediately", tmp_path / "mcp.json"), wt.path, wt.branch, log_dir
    )
    child.process.wait(timeout=20)
    assert not child.running, "the child has to be gone for this to test anything"

    agent = await_registration(
        child,
        _roster({"id": "GRPH-A1", "worktree": str(wt.path), "enrolment_id": "seat-1"}),
        window=5,
        poll=0.05,
    )

    assert agent["id"] == "GRPH-A1"
    assert child.agent_id == "GRPH-A1"
    assert child.registration_latency is not None
    assert child.stopped_because is None, "a worker that did its job was not stopped"


def test_a_child_that_exited_without_registering_is_still_called_broken(
    git_repo: Path, tmp_path: Path, scripts, log_dir: Path
):
    """The control. Asking the roster first must not turn the silent drop into a pass —
    that is the failure S2 exists to make loud."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    child = spawn(
        _launch(scripts, "exits_badly", tmp_path / "mcp.json", adapter="codex"),
        wt.path, wt.branch, log_dir,
    )
    child.process.wait(timeout=20)

    with pytest.raises(LaunchFailed) as exc:
        await_registration(child, _roster(), window=5, poll=0.05)
    assert "codex" in str(exc.value) and "3" in str(exc.value)


# --- GRPH-3298: an adopted child's token must not read as exit when it cannot be compared ---


@pytest.mark.parametrize("case", ["no_token", "unreadable", "legacy", "tz_change"])
def test_attached_process_does_not_read_an_unknown_token_as_exit(case, monkeypatch):
    """GRPH-3298 defect 2 (adopted child): a missing, unreadable or differently-formatted
    start token is unknown, not exit. Reading it as exit dropped the live child from the
    keep list and let the sweep signal it and its helper.

    Sabotage: restore `now != self.start_token` in `AttachedProcess.poll` (legacy case), or drop
    the TZ=UTC/LC_ALL=C env on the lstart call in `hostos.process_start_token`
    (tz_change case), and poll reads exit.
    """
    from gbfleet import hostos
    from gbfleet.spawn import AttachedProcess

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        # Windows can lack WMIC. Exercise each isolated comparison even when
        # the host cannot supply a token, keeping the real read for the TZ case.
        token = "utc:Tue Dec 29 04:45:06 2026"
        if case == "tz_change":
            token = hostos.process_start_token(proc.pid)
            if not hostos.WINDOWS:
                assert token
            monkeypatch.setenv("TZ", "Pacific/Kiritimati")
            monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
        else:
            current = None if case == "unreadable" else token
            monkeypatch.setattr("gbfleet.spawn.process_start_token", lambda pid: current)
        if case == "no_token":
            adopted = AttachedProcess(proc.pid, None)
        elif case == "legacy":
            adopted = AttachedProcess(proc.pid, "Mon Dec 28 10:00:00 2026")
        else:
            adopted = AttachedProcess(proc.pid, token)
        assert adopted.poll() is None, "an unknown or changed-format token read as exit"
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.parametrize("marker", ["", "recorded-marker"])
def test_attached_process_still_exits_on_a_reused_pid(monkeypatch, marker):
    """A different token and no matching marker mean the pid was reused."""
    from gbfleet.spawn import AttachedProcess

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        monkeypatch.setattr("gbfleet.spawn.process_start_token", lambda pid: "utc:different")
        monkeypatch.setattr("gbfleet.hostos.process_env_marker", lambda pid: "another-child")
        adopted = AttachedProcess(proc.pid, "utc:recorded", marker=marker)
        assert adopted.poll() == 0
    finally:
        proc.kill()
        proc.wait(timeout=5)


# --- GRPH-3302: stop() signals an adopted child only on a positive identity match ------


def _adopted_child(pid: int, token, tmp_path: Path, marker: str = "") -> Child:
    from gbfleet.spawn import AttachedProcess

    return Child(
        adapter="fake", worktree=tmp_path, branch="gb/w-1", base="",
        seat_path=tmp_path / ".seat", process=AttachedProcess(pid, token, marker=marker),
        started_at=time.monotonic(), log_dir=tmp_path, attached=True, marker=marker,
    )


def test_stop_refuses_an_adopted_child_whose_identity_is_unknown(tmp_path, monkeypatch):
    """GRPH-3302: an adopted pid whose identity cannot be proven is not signalled — it may
    have been reused by a stranger. The refusal is reported.

    Sabotage: drop the identity gate in `stop` and the stranger's group is signalled.
    """
    from gbfleet import hostos, observe

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **spawn_kwargs(),
    )
    try:
        # Force a genuinely unknown identity on both platforms. A different
        # legacy token can give a definite mismatch on a POSIX host.
        monkeypatch.setattr("gbfleet.spawn.process_start_token", lambda pid: None)
        child = _adopted_child(proc.pid, "utc:recorded", tmp_path)
        assert child.running
        signalled = []
        monkeypatch.setattr(hostos.ProcessTree, "terminate", lambda self: signalled.append(self.pid))
        monkeypatch.setattr(hostos.ProcessTree, "kill", lambda self: signalled.append(self.pid))
        heard = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            result = stop(child, Reason.WALL_CLOCK, grace=0.1)
        assert not signalled, "an unknown-identity adopted pid was signalled"
        assert result.exit_code is None
        assert any(e == "stop_refused_unknown_identity" for e, _ in heard), heard
        assert proc.poll() is None, "the stranger was killed"
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_stop_signals_an_adopted_child_on_a_positive_identity_match(tmp_path, monkeypatch):
    """The control: a matching start token is a positive identity, so stop() signals.

    The spy is `ProcessTree.terminate` / `kill`, which is what `stop` calls on every
    platform. POSIX implements those with `_signal_group_posix`. Windows never calls
    that: an adopted child has no job, `terminate` is a no-op, and `kill` is
    `taskkill`. Spying only the POSIX helper fails on Windows while the stop still
    happened.

    Sabotage: make the gate refuse on `is not False` (instead of `is not True`) and a
    matched child is no longer signalled.
    """
    from gbfleet import hostos

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **spawn_kwargs(),
    )
    try:
        # Windows runners can lack WMIC. Supply the creation time at the same
        # boundary used by poll() and stop(), keeping the real process and tree.
        if hostos.WINDOWS:
            token = "CreationDate=20261229044506.000000+000"
            monkeypatch.setattr("gbfleet.spawn.process_start_token", lambda pid: token)
        else:
            token = hostos.process_start_token(proc.pid)
            assert token
        child = _adopted_child(proc.pid, token, tmp_path)
        signalled = []
        monkeypatch.setattr(
            hostos.ProcessTree, "terminate",
            lambda self: signalled.append(("terminate", self.pid)),
        )
        monkeypatch.setattr(
            hostos.ProcessTree, "kill",
            lambda self: signalled.append(("kill", self.pid)),
        )
        result = stop(child, Reason.WALL_CLOCK, grace=0.1)
        # The spies leave the process alive. Windows needs the second step
        # because an adopted child has no console group of its own.
        assert result.escalated
        assert signalled == [("terminate", proc.pid), ("kill", proc.pid)]
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_stop_rechecks_adopted_identity_before_escalating(tmp_path, monkeypatch):
    """A match before TERM cannot authorize KILL after the grace period."""
    from gbfleet import hostos, observe

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **spawn_kwargs(),
    )
    try:
        token = "utc:recorded"
        monkeypatch.setattr("gbfleet.spawn.process_start_token", lambda pid: token)
        child = _adopted_child(proc.pid, token, tmp_path)
        signalled = []

        def terminate(tree):
            nonlocal token
            signalled.append("terminate")
            token = None

        monkeypatch.setattr(hostos.ProcessTree, "terminate", terminate)
        monkeypatch.setattr(hostos.ProcessTree, "kill", lambda self: signalled.append("kill"))
        heard = []
        with observe.listening(lambda event, fields: heard.append(event)):
            result = stop(child, Reason.WALL_CLOCK, grace=0.1)
        assert signalled == ["terminate"]
        assert not result.escalated and result.exit_code is None
        assert "stop_refused_unknown_identity" in heard
    finally:
        proc.kill()
        proc.wait(timeout=5)

