"""GRPH-576: the platform differences, and what a POSIX host can honestly check.

**Read this before trusting a green run here.** Most of `hostos` has two branches and
this machine can only execute one of them. A passing suite on macOS or Linux says
nothing whatever about the Windows path — that was verified separately, on the box,
with `scripts/verify_hostos_windows.py`, and its output is recorded on GRPH-576.

What IS checked here, and is worth checking:

* the POSIX branch still does what it did before the port (the rest of the suite covers
  this too — 572 tests that never knew `hostos` existed);
* the decisions that are expressible as data rather than as code paths, above all
  `JOB_LIMIT_FLAGS == 0`, which is untestable off Windows and destructive if wrong;
* that the two branches agree about their own shape, so a Windows host cannot silently
  take a POSIX-shaped path.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gbfleet import hostos  # noqa: E402
from gbfleet.hostos import (  # noqa: E402
    AlreadyLocked,
    ProcessTree,
    lock_exclusive,
    read_at,
    spawn_kwargs,
    user_tag,
    write_at,
)

posix_only = pytest.mark.skipif(hostos.WINDOWS, reason="POSIX branch")


# --- the decision that cannot be tested where it applies ---------------------------

def test_the_job_object_does_not_kill_children_when_the_supervisor_dies():
    """`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` is 0x2000 and works — it was measured. It is
    not used, and this is the only place that can say so from a POSIX host.

    With it set, a supervisor crash kills every child instantly. `lock.py`'s `Takeover`
    exists so a new supervisor can ADOPT those children instead, and salvage recovers
    their uncommitted work at reap. The flag would delete a worker's work on a crash,
    on Windows only, and no test on any platform would go red.
    """
    assert hostos.JOB_LIMIT_FLAGS == 0, (
        "a job limit flag was set on children's job objects. If it is "
        "KILL_ON_JOB_CLOSE (0x2000), a supervisor crash now destroys every child's "
        "uncommitted work on Windows, and the adoption path in lock.py is dead code."
    )


def test_the_lock_byte_is_past_the_holder_record():
    """`lock.py` reads 4096 bytes from offset 0 to find out who holds the lock. Windows
    locking is MANDATORY, so if the lock sat inside that range the refused process could
    not read it, and `RepoLocked` would stop being able to name anyone — on Windows
    only, while the POSIX tests stayed green."""
    assert hostos._LOCK_BYTE >= 4096


# --- positional IO -----------------------------------------------------------------

def test_read_at_and_write_at_round_trip(tmp_path: Path):
    path = tmp_path / "f"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        write_at(fd, b"holder-record", 0)
        assert read_at(fd, 4096, 0).rstrip(b"\x00") == b"holder-record"
    finally:
        os.close(fd)


def test_write_at_does_not_depend_on_the_file_offset(tmp_path: Path):
    """The Windows implementation seeks, so a caller that had moved the offset would
    otherwise write somewhere else entirely."""
    path = tmp_path / "f"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        write_at(fd, b"AAAA", 0)
        os.lseek(fd, 3000, os.SEEK_SET)
        write_at(fd, b"BBBB", 0)
        assert read_at(fd, 4, 0) == b"BBBB"
    finally:
        os.close(fd)


# --- the lock ----------------------------------------------------------------------

def test_a_second_holder_is_refused(tmp_path: Path):
    path = tmp_path / "lock"
    first = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    second = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        lock_exclusive(first)
        with pytest.raises(AlreadyLocked):
            lock_exclusive(second)
    finally:
        os.close(first)
        os.close(second)


def test_the_record_is_readable_while_the_lock_is_held(tmp_path: Path):
    """The property that makes `RepoLocked`'s message possible. Trivially true under
    advisory POSIX locking; the reason `_LOCK_BYTE` exists at all under mandatory
    Windows locking."""
    path = tmp_path / "lock"
    first = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    second = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        write_at(first, b'{"pid": 42}', 0)
        lock_exclusive(first)
        assert b'"pid": 42' in read_at(second, 4096, 0)
    finally:
        os.close(first)
        os.close(second)


def test_the_lock_is_released_when_the_holder_dies(tmp_path: Path):
    """The kernel liveness check the whole design rests on: no stale-lock state, no
    PID-reuse window. Verified by killing a real process rather than asserting it."""
    path = tmp_path / "lock"
    src = (
        "import os, sys, time\n"
        f"sys.path.insert(0, {str(Path(hostos.__file__).parent.parent)!r})\n"
        "from gbfleet.hostos import lock_exclusive\n"
        f"fd = os.open({str(path)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
        "lock_exclusive(fd)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", src], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        mine = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with pytest.raises(AlreadyLocked):
                lock_exclusive(mine)
        finally:
            os.close(mine)
    finally:
        holder.kill()
        holder.wait(timeout=10)

    deadline = time.monotonic() + 10
    while True:
        mine = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            lock_exclusive(mine)
            return
        except AlreadyLocked:
            if time.monotonic() > deadline:
                pytest.fail("the lock outlived the process holding it")
            time.sleep(0.1)
        finally:
            os.close(mine)


# --- identity and spawn shape ------------------------------------------------------

def test_user_tag_is_usable_in_a_path():
    tag = user_tag()
    assert tag and "/" not in tag and "\\" not in tag and " " not in tag


def test_spawn_kwargs_match_the_platform():
    kwargs = spawn_kwargs()
    if hostos.WINDOWS:
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
        assert "start_new_session" not in kwargs, (
            "start_new_session is a POSIX concept and Popen ignores it on Windows — a "
            "child left in the supervisor's own group takes the supervisor's CTRL_BREAK"
        )
    else:
        assert kwargs == {"start_new_session": True}


# --- the process tree --------------------------------------------------------------

# The marker is published by rename, never written in place: the parent polls
# `marker.exists()`, and a file created by `open(path, 'w')` exists before its pid is
# flushed. On a loaded Windows runner the poll caught that window and `int('')` raised
# (CI, 2026-12-21). Existence must mean the content is complete.
_SPAWNS_A_HELPER = (
    "import os, subprocess, sys, time\n"
    "h = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
    "tmp = sys.argv[1] + '.tmp'\n"
    "with open(tmp, 'w') as f:\n"
    "    f.write(str(h.pid))\n"
    "os.replace(tmp, sys.argv[1])\n"
    "time.sleep(300)\n"
)


def _alive(pid: int) -> bool:
    if hostos.WINDOWS:  # pragma: no cover - the box, not here
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_killing_the_tree_takes_the_helpers_with_it(tmp_path: Path):
    """The whole reason `ProcessTree` exists. A vendor CLI's helpers are its children,
    and a supervisor that kills only the leader leaves them running and working — which
    costs money and produces conflicting edits in a worktree nobody is watching."""
    marker = tmp_path / "helper.pid"
    top = subprocess.Popen(
        [sys.executable, "-c", _SPAWNS_A_HELPER, str(marker)], **spawn_kwargs()
    )
    tree = ProcessTree(top)
    try:
        deadline = time.monotonic() + 20
        while not marker.exists():
            if time.monotonic() > deadline:
                pytest.fail("the helper never started")
            time.sleep(0.1)
        helper = int(marker.read_text().strip())
        assert _alive(top.pid) and _alive(helper)

        # Checked BEFORE killing anything. If the child is not its own group leader the
        # kill below would reach pytest, and this test's failure mode would be the whole
        # run dying by signal with no output — which is exactly what happened while it
        # was being written, twice, and cost far more time than the check costs.
        if not hostos.WINDOWS:
            assert os.getpgid(top.pid) != os.getpgid(0), (
                "the child shares this process's group, so killing its tree would kill "
                "the test runner. Refusing to run the kill."
            )

        tree.kill()
        top.wait(timeout=20)

        deadline = time.monotonic() + 20
        while _alive(helper):
            if time.monotonic() > deadline:
                pytest.fail(
                    f"helper {helper} survived its leader being killed — the supervisor "
                    "would leave it running and paying"
                )
            time.sleep(0.1)
    finally:
        tree.close()
        if top.poll() is None:
            top.kill()
        if marker.exists():
            pid = int(marker.read_text().strip())
            if _alive(pid):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass


def test_closing_the_tree_handle_leaves_the_children_running(tmp_path: Path):
    """`close()` releases the handle; it must not be a kill.

    This is `JOB_LIMIT_FLAGS == 0` observed from the outside rather than asserted as a
    number, and it is the behaviour adoption depends on: a supervisor that exits leaves
    its children for the next one, which is why `lock.py` bothers to report a takeover.
    """
    top = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                           **spawn_kwargs())
    tree = ProcessTree(top)
    try:
        tree.close()
        time.sleep(1)
        # `poll()`, not `_alive()`. `top` is OUR child, so once it dies it becomes a
        # zombie until reaped — and `os.kill(pid, 0)` succeeds on a zombie. Sabotage
        # caught this: making `close()` kill the tree left the test green, because the
        # corpse still answered. `poll()` reads the exit status and cannot be fooled.
        assert top.poll() is None, (
            "closing the tree handle killed the child. On Windows that means "
            "KILL_ON_JOB_CLOSE is set, and a supervisor crash now destroys every "
            "child's uncommitted work instead of leaving it to be adopted."
        )
    finally:
        top.kill()
        top.wait(timeout=10)


# --- a console break never leaves the child's own group (GRPH-2484) ------------------

class _FakePopen:
    pid = 424242
    returncode = None

    def poll(self):
        return None


def _windows_breaks(monkeypatch, **tree_kwargs) -> list[tuple[int, int]]:
    """Run `terminate()` down the WINDOWS branch and return every `os.kill` it made.

    Forced onto that branch on every host, so a POSIX run checks the decision too: the
    branch is a pure decision about whether to call `os.kill`, and `os.kill` is mocked,
    so nothing is signalled anywhere. `_make_job` is stubbed so no job object is made.
    """
    import signal as _signal

    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_make_job", lambda: None, raising=False)
    monkeypatch.setattr(_signal, "CTRL_BREAK_EVENT", 1, raising=False)
    monkeypatch.setattr(hostos.os, "kill", lambda pid, sig: calls.append((pid, sig)))
    hostos.ProcessTree(_FakePopen(), **tree_kwargs).terminate()
    return calls


def test_terminate_sends_no_break_to_a_process_that_leads_no_group(monkeypatch):
    """GenerateConsoleCtrlEvent addresses a process GROUP. Given a pid that leads none it
    does not fail: the event reaches every process on the console — in CI the pytest
    runner and its xdist workers, which die with 0xC000013A and print no failing test
    (GRPH-2484). A Popen started without `spawn_kwargs()`, and any adopted pid, cannot be
    shown to lead a group, so neither gets a break; `kill()` is the guaranteed path.

    Sabotage: restore the unconditional `os.kill(self.pid, CTRL_BREAK_EVENT)` and the
    first two assertions fail.
    """
    assert _windows_breaks(monkeypatch) == [], (
        "terminate() sent a console break to a pid nobody declared a group leader: on "
        "Windows that reaches the supervisor and everything sharing its console"
    )
    assert _windows_breaks(monkeypatch, attached=True, own_group=True) == [], (
        "terminate() sent a console break to an ADOPTED pid — it cannot be vouched for, "
        "and it may since have been reused by a process in our own group"
    )


def test_terminate_still_breaks_a_child_spawn_put_in_its_own_group(monkeypatch):
    """The other half: the graceful stop stays for the children that can take it, or
    every Windows child is killed outright and loses what it was flushing."""
    assert _windows_breaks(monkeypatch, own_group=True) == [(_FakePopen.pid, 1)]


def test_terminate_sends_no_break_to_a_child_that_already_exited(monkeypatch):
    """A child that led its own group and has exited leads none now, so a break to its
    pid would reach the whole console (GRPH-3750).

    Sabotage: drop the `poll()` check in `terminate()` and this fails.
    """
    class _Exited(_FakePopen):
        returncode = 0

        def poll(self):
            return 0

    import signal as _signal

    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_make_job", lambda: None, raising=False)
    monkeypatch.setattr(_signal, "CTRL_BREAK_EVENT", 1, raising=False)
    monkeypatch.setattr(hostos.os, "kill", lambda pid, sig: calls.append((pid, sig)))
    hostos.ProcessTree(_Exited(), own_group=True).terminate()
    assert calls == [], "terminate() sent a console break to a child that had exited"


def test_spawn_declares_its_child_a_group_leader(tmp_path: Path):
    """`spawn()` is the one caller that SAW `spawn_kwargs()` reach Popen, so it is the
    one that says so. Without it every Windows child loses its graceful stop."""
    from gbfleet.spawn import Launch, spawn

    script = tmp_path / "s.py"
    script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    launch = Launch(
        adapter="fake",
        argv=[sys.executable, str(script)],
        seat_path=tmp_path / "seat.json",
        config={"mcpServers": {}},
        instruction="",
    )
    child = spawn(launch, tmp_path, "gb/x", tmp_path / "logs")
    try:
        assert child.tree is not None and child.tree.own_group is True
    finally:
        child.process.kill()
        child.process.wait(timeout=10)


@posix_only
def test_the_posix_branch_still_uses_a_session_and_killpg(tmp_path: Path):
    """Named so the port cannot quietly change behaviour on the platform that already
    worked. `start_new_session` is what makes the child a group leader, and `killpg`
    only reaches the helpers because of it."""
    assert spawn_kwargs() == {"start_new_session": True}
    top = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                           **spawn_kwargs())
    try:
        assert os.getpgid(top.pid) == top.pid, "the child is not its own group leader"
    finally:
        top.kill()
        top.wait(timeout=10)


@posix_only
def test_signalling_a_group_we_are_in_is_refused(tmp_path: Path):
    """The guard that turns a catastrophe into a complaint.

    A child that never got its own session is in the supervisor's group, and `killpg`
    would then reach the supervisor, every sibling worker, and the operator's shell. The
    symptom is the entire session dying by signal with no output — unattributable, and
    found here only because it happened twice while building this.
    """
    from gbfleet.hostos import WouldSignalOurselves, _signal_group_posix

    # Deliberately NOT given its own session, which is the regression being guarded.
    sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert os.getpgid(sibling.pid) == os.getpgid(0), "test setup is not reproducing it"
        with pytest.raises(WouldSignalOurselves):
            _signal_group_posix(sibling.pid, 9)
        assert _alive(sibling.pid), "the guard raised but signalled anyway"
    finally:
        sibling.kill()
        sibling.wait(timeout=10)


def test_spawn_attaches_a_process_tree(tmp_path: Path, git_repo: Path):
    """`stop()` falls back to building a `ProcessTree` when the child has none, and on
    POSIX that fallback is indistinguishable from the real thing — which is why removing
    the attachment in `spawn()` survived sabotage here.

    On Windows it is emphatically not the same. The job object is what owns the tree,
    and one created at stop-time cannot contain helpers the child spawned minutes
    earlier: they are outside the job and survive the kill. So the attachment is
    asserted directly, on every platform, rather than inferred from behaviour on the one
    platform where its absence does no harm.
    """
    from gbfleet.spawn import Launch, spawn

    script = tmp_path / "s.py"
    script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    launch = Launch(
        adapter="fake",
        argv=[sys.executable, str(script)],
        seat_path=tmp_path / "seat.json",
        config={"mcpServers": {}},
        instruction="",
    )
    child = spawn(launch, tmp_path, "gb/x", tmp_path / "logs")
    try:
        assert child.tree is not None, (
            "spawn() did not attach a ProcessTree. On Windows the job object would then "
            "be created at stop() time, too late to contain the helpers the child had "
            "already spawned — they would survive the kill and keep working."
        )
        assert child.tree.pid == child.pid
    finally:
        child.process.kill()
        child.process.wait(timeout=10)


# --- keeping a credential to its owner ---------------------------------------------

def test_restrict_to_owner_closes_a_file_that_was_open(tmp_path: Path):
    """The property, not the number.

    On POSIX this is `chmod`; on Windows it is `icacls`, because `chmod` there succeeds
    and restricts nothing — measured, `0o600` in and `0o666` out. Asserting the property
    is what lets one test mean the same thing on both.
    """
    path = tmp_path / "seat"
    path.write_text("gb_sk_live", encoding="utf-8")
    if not hostos.WINDOWS:
        os.chmod(path, 0o644)
    assert not hostos.is_owner_only(path) or hostos.WINDOWS

    assert hostos.restrict_to_owner(path) is True
    assert hostos.is_owner_only(path)
    assert path.read_text(encoding="utf-8") == "gb_sk_live", "restricted it from its owner"


def test_is_owner_only_is_false_for_a_readable_file(tmp_path: Path):
    """The control. A checker that answered True unconditionally would make every
    caller's verification meaningless while every test stayed green."""
    path = tmp_path / "public"
    path.write_text("x", encoding="utf-8")
    if hostos.WINDOWS:  # pragma: no cover - exercised on the box
        pytest.skip("POSIX modes; the Windows equivalent runs in the box script")
    os.chmod(path, 0o644)
    assert hostos.is_owner_only(path) is False
    os.chmod(path, 0o604)
    assert hostos.is_owner_only(path) is False, "other-readable but reported private"
    os.chmod(path, 0o640)
    assert hostos.is_owner_only(path) is False, "group-readable but reported private"


def test_is_owner_only_says_no_rather_than_raising_for_a_missing_file(tmp_path: Path):
    assert hostos.is_owner_only(tmp_path / "nope") is False


def test_a_directory_can_be_restricted_too(tmp_path: Path):
    """`state_root` holds the lock file and the fleet log, and makes the same promise."""
    d = tmp_path / "state"
    d.mkdir()
    assert hostos.restrict_to_owner(d) is True
    assert hostos.is_owner_only(d)


def test_a_restricted_directory_is_still_usable_by_its_owner(tmp_path: Path):
    """The half that was missing, and it cost the whole tool.

    `0o600` on a directory strips the execute bit, and a directory without `x` cannot be
    traversed. `state_root()` got the file mode, so the supervisor could not open its own
    lock file and neither `up` nor `stdio` could start — while three tests stayed green,
    because every one of them asked "can anyone else read this" and none asked "and can
    I still use it" (GRPH-600).

    Found by `gbfleet doctor` on its first run, not by this suite.
    """
    d = tmp_path / "state"
    d.mkdir()
    assert hostos.restrict_to_owner(d) is True

    inside = d / "repo.lock"
    inside.write_text("holder record", encoding="utf-8")
    assert inside.read_text(encoding="utf-8") == "holder record"
    assert [p.name for p in d.iterdir()] == ["repo.lock"], "the directory cannot be listed"

    if not hostos.WINDOWS:
        mode = d.stat().st_mode & 0o777
        assert mode & 0o100, f"the owner's execute bit is gone: {oct(mode)}"


def test_a_windows_directory_grant_is_inherited_by_what_is_already_inside(
        tmp_path: Path, monkeypatch):
    """GRPH-1662. `icacls <dir> /inheritance:r /grant:r <user>:(F)` re-propagates the
    directory's ACL to its children, and a bare `(F)` is not inheritable — so a log that
    only had inherited entries was left with none its owner could read. A directory's grant
    carries `(OI)(CI)`; a file's does not, since a file has nothing to hand it down to.

    Driven through a fake `icacls` so the argv is pinned on every platform; the real-ACL
    half is `test_a_file_already_inside_a_restricted_directory_stays_readable`.

    Sabotage: drop the `(OI)(CI)` in `restrict_to_owner` and the directory assertion fails.
    """
    d = tmp_path / "config"
    d.mkdir()
    f = d / "drain.env"
    f.write_text("k", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setenv("USERNAME", "alex")
    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    monkeypatch.setattr(hostos, "is_owner_only", lambda p: True)

    hostos.restrict_to_owner(d)
    hostos.restrict_to_owner(f)
    grants = [c[c.index("/grant:r") + 1] for c in calls if "/grant:r" in c]
    assert grants == ["alex:(OI)(CI)(F)", "alex:(F)"], grants


@pytest.mark.skipif(not hostos.WINDOWS, reason="Windows ACL inheritance")
def test_a_file_already_inside_a_restricted_directory_stays_readable(
        tmp_path: Path):  # pragma: no cover - Windows only
    """The real-ACL half of GRPH-1662: a file that existed before its directory was
    restricted, and had only inherited entries, can still be read by its owner after."""
    d = tmp_path / "config"
    (d / "logs").mkdir(parents=True)
    log = d / "logs" / "drain.err.log"
    log.write_text("the reason\n", encoding="utf-8")

    assert hostos.restrict_to_owner(d) is True
    assert hostos.is_owner_only(d)
    assert log.read_text(encoding="utf-8") == "the reason\n"
    log.write_text("appended\n", encoding="utf-8")


def test_a_restricted_file_does_not_get_the_directory_mode(tmp_path: Path):
    """The control on the split. Handing every path `0o700` would also make both tests
    above pass, while quietly marking every seat file executable."""
    if hostos.WINDOWS:  # pragma: no cover - POSIX modes; icacls has no such distinction
        pytest.skip("POSIX modes; Windows grants full control either way")

    seat = tmp_path / "config.toml"
    seat.write_text("gb_sk_live", encoding="utf-8")
    assert hostos.restrict_to_owner(seat) is True
    assert seat.stat().st_mode & 0o777 == 0o600, "a credential file was made executable"


@posix_only
def test_restrict_to_owner_does_not_trust_chmod_to_have_worked(tmp_path: Path, monkeypatch):
    """It verifies its own work, and says False when the filesystem ignored it.

    Not hypothetical: `chmod` is a silent no-op on FAT32, on many network mounts, and —
    the whole reason this ticket exists — on Windows. A version that returned True
    because the call did not raise would report a credential as protected on exactly the
    filesystems where it is not, which is the failure being fixed rather than a new one.
    """
    path = tmp_path / "seat"
    path.write_text("gb_sk_live", encoding="utf-8")
    os.chmod(path, 0o644)

    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)  # succeeds, changes nothing

    assert hostos.restrict_to_owner(path) is False, (
        "reported success from a chmod that did nothing — a credential would be "
        "recorded as protected while being world-readable"
    )


# --- a clean stop is not a crash ----------------------------------------------------

def test_a_status_the_os_imposed_is_not_read_as_one_the_program_chose():
    """`stop()`'s graceful step is SIGTERM here and CTRL_BREAK on Windows, and the two
    leave completely different traces: `-15` there, `STATUS_CONTROL_C_EXIT` (3221225786)
    on Windows. Neither is a number the program picked."""
    assert hostos.terminated_by_signal(0) is False
    assert hostos.terminated_by_signal(3) is False
    assert hostos.terminated_by_signal(None) is False

    if hostos.WINDOWS:  # pragma: no cover - the box
        assert hostos.terminated_by_signal(hostos.CONTROL_C_EXIT) is True
        assert hostos.terminated_by_signal(-15) is False
    else:
        assert hostos.terminated_by_signal(-15) is True
        assert hostos.terminated_by_signal(-9) is True
        # Not on POSIX: 3221225786 is an ordinary, if odd, exit status here.
        assert hostos.terminated_by_signal(hostos.CONTROL_C_EXIT) is False


def test_exit_meaning_says_stopped_rather_than_printing_the_raw_status():
    """Without this, every child stopped cleanly on Windows is recorded as
    `exited 3221225786` — a shutdown that reads like a crash, on every child, every time
    the supervisor asks one to stop."""
    from gbfleet.adapters import ADAPTERS

    adapter = ADAPTERS["grok"]
    assert adapter.exit_meaning(0) == "finished"
    assert "3" in adapter.exit_meaning(3)

    imposed = hostos.CONTROL_C_EXIT if hostos.WINDOWS else -15
    assert "stopped by signal" in adapter.exit_meaning(imposed), (
        f"a child the supervisor stopped reports {imposed} and the fleet calls it an "
        "ordinary non-zero exit"
    )


# --- is this process sandboxed? (GRPH-838) --------------------------------------------

def test_sandboxed_answers_in_three_ways_and_this_platform_in_one_of_them():
    """`None` is an answer — "this platform cannot be asked" — and it must never collapse
    into `False`, which the doctor would print as PASS. macOS can be asked; nothing else
    can, yet."""
    answer = hostos.sandboxed()
    if sys.platform == "darwin":
        assert answer in (True, False)
    else:
        assert answer is None


def _sandboxed_in(argv_prefix: list[str]) -> str:
    src = Path(__file__).resolve().parents[1] / "src"
    code = (f"import sys; sys.path.insert(0, {str(src)!r}); "
            "from gbfleet import hostos; print(hostos.sandboxed())")
    return subprocess.run([*argv_prefix, sys.executable, "-c", code],
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.mark.skipif(sys.platform != "darwin" or shutil.which("sandbox-exec") is None,
                    reason="a real Seatbelt needs macOS and sandbox-exec")
def test_sandboxed_is_true_inside_a_real_seatbelt_and_false_outside(tmp_path: Path):
    """Against the kernel, not a mock. The profile allows everything — being inside ANY
    Seatbelt is what `sandbox_check` reports, which is exactly the question: the Grok
    profile that killed four children allowed reads everywhere too."""
    profile = tmp_path / "allow-all.sb"
    profile.write_text("(version 1)\n(allow default)\n", encoding="utf-8")

    assert _sandboxed_in(["sandbox-exec", "-f", str(profile)]) == "True"
    assert _sandboxed_in([]) == "False", "the control: the same code from a plain shell"


# --- how much room this machine has left (GRPH-842) --------------------------------
#
# The parser is tested separately from the call that feeds it, on purpose: the macOS
# branch cannot run on Linux and the Linux branch cannot run on macOS, so a suite that
# only ever calls `available_memory()` checks one of the three and reports green.
#
# The Linux branch was ALSO run on a real Linux box rather than left to CI, the same way
# GRPH-576 verified the Windows paths on the box. Measured 2026-09-10 on a 30 GB Ubuntu
# server: `available_memory()` returned 24527056896 (22.8 GB) against a `/proc/meminfo`
# reading of `MemAvailable: 23952204 kB`, `fits` said 30 children, and a Headroom over a
# reader pinned at RESERVE allowed the first child and refused the second. The Windows
# branch has NOT been run on a Windows host and is the one path here nobody has watched.

#: Real `vm_stat` output, captured 2026-09-10 on the 24 GB Apple Silicon box where the
#: memory kill happened. Kept verbatim, including the 16384-byte page size that a
#: hardcoded 4096 would have got wrong by a factor of four.
VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                   140100.
Pages active:                                 397822.
Pages inactive:                               347624.
Pages speculative:                             48267.
Pages throttled:                                   0.
Pages wired down:                             316170.
Pages purgeable:                                9392.
"Translation faults":                    40089326139.
Pages copy-on-write:                      1366069412.
Pages occupied by compressor:                 255790.
"""


def test_parse_vm_stat_sums_the_reclaimable_pages():
    got = hostos._parse_vm_stat(VM_STAT)
    assert got == (140100 + 347624 + 48267) * 16384


def test_parse_vm_stat_excludes_purgeable_and_active():
    """Purgeable is a subset of the partitions above it, not one of its own.

    Measured on that box: free+active+inactive+speculative+wired+compressor came to
    1505773 of 1572864 pages, and adding purgeable (9392) does not close the gap. Counting
    it would double-count; counting `active` would report a busy machine as empty.
    """
    got = hostos._parse_vm_stat(VM_STAT)
    assert got < (140100 + 347624 + 48267 + 9392) * 16384
    assert got < 397822 * 16384 + got  # active is nowhere in the figure


def test_parse_vm_stat_reads_the_page_size_from_the_output():
    small = VM_STAT.replace("page size of 16384 bytes", "page size of 4096 bytes")
    assert hostos._parse_vm_stat(small) == hostos._parse_vm_stat(VM_STAT) // 4


@pytest.mark.parametrize("text", [
    "",
    "Mach Virtual Memory Statistics:\nPages free: 1.\n",          # no page size
    "Mach Virtual Memory Statistics: (page size of 0 bytes)\n",   # nonsense page size
    "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: lots.\n",
])
def test_parse_vm_stat_refuses_what_it_does_not_recognise(text):
    assert hostos._parse_vm_stat(text) is None


def test_a_partial_vm_stat_is_unmeasured_rather_than_small():
    """One missing counter must not read as a machine that is suddenly out of room.

    Returning the sum of what was found would make the gate stop spawning for a reason
    nobody could see — the exact failure this whole change exists to remove.
    """
    without_inactive = "\n".join(
        line for line in VM_STAT.splitlines() if not line.startswith("Pages inactive")
    )
    assert hostos._parse_vm_stat(without_inactive + "\n") is None


@pytest.mark.real_memory
def test_available_memory_answers_on_this_host():
    """Whatever platform runs the suite, the answer is a plausible number or None."""
    got = hostos.available_memory()
    if got is None:
        assert sys.platform not in ("darwin",) and os.name != "nt", (
            "this platform has a branch; None means it stopped working"
        )
        return
    assert 0 < got < 2**50


@pytest.mark.real_memory
@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/meminfo")
def test_proc_branch_agrees_with_meminfo():
    stated = None
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            stated = int(line.split()[1]) * 1024
    if stated is None:  # pragma: no cover - kernel older than 3.14
        pytest.skip("no MemAvailable on this kernel")
    got = hostos._available_proc()
    # Not equality: the two readings are taken microseconds apart on a live machine.
    assert got is not None and abs(got - stated) < stated * 0.25


_RAW_SESSION_FLAG = re.compile(r"^\s*start_new_session\s*=\s*True\s*,?\s*$")


def test_the_suite_does_not_pass_start_new_session_as_a_raw_popen_flag():
    """`start_new_session=True` is POSIX. Popen ignores it on Windows, so the child
    stays in pytest's process group; `stop()`'s CTRL_BREAK then hits the CI shell
    (pwsh debugger / cmd.exe `Terminate batch job`) and the Windows job dies at ~5%
    — GRPH-855 / PR #759. `spawn_kwargs()` is the portable form.
    """
    root = Path(__file__).resolve().parent
    offenders = []
    for path in sorted(root.rglob("*.py")):
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _RAW_SESSION_FLAG.match(line):
                offenders.append(f"{path.name}:{i}")
    assert not offenders, (
        "start_new_session=True is ignored on Windows; use **spawn_kwargs() so a "
        f"CTRL_BREAK stays in the child's group: {offenders}"
    )


# --- reading where a process works, so a reap can stop what a child left (GRPH-3289) --

@posix_only
def test_process_cwds_reads_this_processs_working_directory():
    got = hostos.process_cwds([os.getpid()])
    assert os.getpid() in got, "the one pid whose cwd this host can certainly read"
    assert Path(got[os.getpid()]).resolve() == Path(os.getcwd()).resolve()


@posix_only
def test_process_cwds_reads_a_non_ascii_working_directory(tmp_path):
    """macOS `lsof` under LC_ALL=C writes non-ASCII path bytes as ``\\xNN``. A
    worktree on such a path would not match, and its leftovers would not be swept
    (GRPH-3298). The C locale belongs on `ps lstart` only.

    Sabotage: pass TZ=UTC/LC_ALL=C from every `_proc_tool` call and, on macOS,
    this path no longer matches.
    """
    folder = tmp_path / "work-日本語"
    folder.mkdir()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        cwd=str(folder),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        got = hostos.process_cwds([proc.pid])
        assert proc.pid in got, "the cwd was unreadable"
        assert Path(got[proc.pid]).resolve() == folder.resolve()
        assert "\\x" not in got[proc.pid]
    finally:
        proc.kill()
        proc.wait(timeout=5)


@posix_only
def test_the_utc_c_locale_is_only_on_the_lstart_call(monkeypatch):
    """`process_cwds` and the other listings inherit the process locale.
    `process_start_token` is the one call that forces TZ=UTC and LC_ALL=C.

    Sabotage: set that env on every `_proc_tool` call and a non-lstart ask
    carries it too.
    """
    seen: list[tuple[list[str], dict | None]] = []
    real = hostos.subprocess.run

    def run(argv, *args, **kwargs):
        seen.append((list(argv), kwargs.get("env")))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(hostos.subprocess, "run", run)
    token = hostos.process_start_token(os.getpid())
    assert token and token.startswith("utc:")
    assert hostos.process_command(os.getpid())
    hostos.process_cwds([os.getpid()])

    def _is_lstart(argv: list[str]) -> bool:
        return len(argv) >= 3 and argv[0] == "ps" and argv[2] == "lstart="

    lstart = [env for argv, env in seen if _is_lstart(argv)]
    others = [(argv, env) for argv, env in seen if not _is_lstart(argv)]
    assert lstart and all(
        env is not None and env.get("TZ") == "UTC" and env.get("LC_ALL") == "C"
        for env in lstart
    )
    assert others, "no non-lstart tool call was observed"
    leaked = [
        (argv, None if env is None else {"TZ": env.get("TZ"), "LC_ALL": env.get("LC_ALL")})
        for argv, env in others
    ]
    assert all(env is None for _argv, env in others), leaked


@posix_only
def test_own_live_pids_includes_self_and_excludes_other_users():
    pids = hostos.own_live_pids()
    assert os.getpid() in pids
    # pid 1 belongs to root. A non-root supervisor cannot signal it and it cannot be
    # this user's child, so it is not a candidate — and must not fill the uncertain list.
    if os.getuid() != 0:
        assert 1 not in pids


def test_cwd_sweep_is_unsupported_on_windows(monkeypatch):
    monkeypatch.setattr(hostos, "WINDOWS", True)
    assert not hostos.cwd_sweep_supported()
    assert hostos.own_live_pids() == []
    assert hostos.process_cwds([os.getpid()]) == {}


@posix_only
def test_process_cwds_omits_a_pid_whose_cwd_cannot_be_read():
    # Absent means "could not look", not "outside every worktree". A pid that is not
    # there must not be mapped to a directory, and an empty ask reads nothing.
    assert hostos.process_cwds([]) == {}
    ghost = 2**22 + 12345  # beyond any live pid on either platform
    assert ghost not in hostos.process_cwds([ghost])


@posix_only
def test_process_parents_reads_this_processs_parent():
    parents = hostos.process_parents()
    assert parents.get(os.getpid()) == os.getppid()
    ghost = 2**22 + 12345
    assert ghost not in parents


def test_process_parents_is_empty_on_windows(monkeypatch):
    monkeypatch.setattr(hostos, "WINDOWS", True)
    assert hostos.process_parents() == {}


# --- the marker and the program name (GRPH-3294) ------------------------------------


# A child that says so once its interpreter is running. On macOS `Popen` can return
# before the kernel has finished the exec, and until then `process_env_marker`
# answers None, "could not look" (GRPH-3374). Waiting for the line orders the read
# after the exec, without a sleep or a time budget.
_READY_THEN_SLEEP = "import time; print(flush=True); time.sleep(30)"


def _ready_child(argv: list[str], **popen_kwargs) -> subprocess.Popen:
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **popen_kwargs
    )
    if not proc.stdout.readline():
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError("the child exited before it was ready")
    return proc


@posix_only
def test_process_env_marker_reads_the_marker_and_separates_absent_from_unreadable():
    marker = "hostos-test-marker-0123456789"
    marked = _ready_child(
        [sys.executable, "-c", _READY_THEN_SLEEP],
        env={**os.environ, hostos.CHILD_MARKER_ENV: marker},
    )
    unmarked_env = {k: v for k, v in os.environ.items() if k != hostos.CHILD_MARKER_ENV}
    plain = _ready_child([sys.executable, "-c", _READY_THEN_SLEEP], env=unmarked_env)
    try:
        assert hostos.process_env_marker(marked.pid) == marker
        # Readable and carries no marker: "" — distinct from None, "could not look".
        assert hostos.process_env_marker(plain.pid) == ""
        ghost = 2**22 + 12345
        assert hostos.process_env_marker(ghost) is None
    finally:
        for proc in (marked, plain):
            proc.kill()
            proc.wait(timeout=5)
            proc.stdout.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
def test_process_env_marker_counts_empty_arguments_before_the_environment():
    marker = "a" * 32
    token = f"{hostos.CHILD_MARKER_ENV}={marker}"
    proc = _ready_child(
        ["", "-c", _READY_THEN_SLEEP, "", token],
        executable=sys.executable, env={"EXAMPLE": f"text {token}"},
    )
    try:
        assert hostos.process_env_marker(proc.pid) == ""
    finally:
        proc.kill()
        proc.wait(timeout=5)
        proc.stdout.close()


@posix_only
def test_process_name_is_the_program_and_never_the_arguments():
    secret = "FAKE-SECRET-in-argv-9d2c"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", secret],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        name = hostos.process_name(proc.pid)
        assert name, "the program name of a live own process must be readable"
        assert secret not in name
        assert "-c" not in name and "sleep" not in name
        ghost = 2**22 + 12345
        assert hostos.process_name(ghost) is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_hostos_imports_where_signal_has_no_sigkill():
    """Windows' signal module has no SIGKILL. A default argument naming it is
    evaluated at import, so every fleet test module that imports hostos failed
    collection on the Windows CI legs (GRPH-3294: all three shards exit 2, the
    error hidden in the redirected collect-only output). Import in a subprocess
    with SIGKILL absent — on Windows it already is."""
    code = (
        "import signal\n"
        "if hasattr(signal, 'SIGKILL'):\n"
        "    del signal.SIGKILL\n"
        "import gbfleet.hostos\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


# --- GRPH-3298: a name that is not valid UTF-8, and a start time that moves with TZ -----


class _FakeProcPath(type(Path())):
    """Redirect `/proc` (and everything under it) at a fixture directory, so the Linux
    branch runs on macOS too and a stat entry can hold bytes a real host would."""

    proc_dir: Path | None = None

    def __new__(cls, *args, **kwargs):
        if args:
            text = str(args[0])
            if text == "/proc":
                return Path(cls.proc_dir)
            if text.startswith("/proc/"):
                return Path(cls.proc_dir) / text[len("/proc/"):]
        return Path(*args, **kwargs)


@posix_only
def test_process_parents_and_name_read_a_stat_cut_inside_a_character(tmp_path, monkeypatch):
    """A comm with spaces, a closing parenthesis and bytes cut inside a multi-byte
    character must not raise out of the host-wide listing (GRPH-3298 defect 1)."""
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()
    # "a b) " then the first two bytes of 日 (e6 97 a5) — cut inside the character.
    cut = b"a b) \xe6\x97"
    tricky = proc_dir / "101"
    tricky.mkdir()
    (tricky / "stat").write_bytes(b"101 (" + cut + b") S 42 101 101 0 -1 0\n")
    (tricky / "comm").write_bytes(cut + b"\n")
    normal = proc_dir / "202"
    normal.mkdir()
    (normal / "stat").write_bytes(b"202 (python) S 1 202 202 0 -1 0\n")
    (normal / "comm").write_bytes(b"python\n")

    monkeypatch.setattr(hostos, "Path", _FakeProcPath)
    monkeypatch.setattr(_FakeProcPath, "proc_dir", proc_dir)

    parents = hostos.process_parents()
    assert parents is not None
    assert parents[101] == 42, "the cut name broke the ppid parse or the whole listing"
    assert parents[202] == 1
    name = hostos.process_name(101)
    assert name and name.startswith("a b)"), name


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl PR_SET_NAME is Linux")
def test_a_real_process_with_a_cut_cjk_name_does_not_break_the_listing():
    """The kernel cuts comm at 15 bytes; 'xx日本語サーバー' is cut inside a character.
    Reproduced with a real process, the way the defect was found (GRPH-3298)."""
    code = (
        "import ctypes, time\n"
        "libc = ctypes.CDLL(None)\n"
        "libc.prctl(15, 'xx日本語サーバー'.encode('utf-8'), 0, 0, 0)\n"
        "time.sleep(300)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        parents = hostos.process_parents()
        assert parents is not None and proc.pid in parents
        assert hostos.process_name(proc.pid), "the cut name read as nothing or raised"
    finally:
        proc.kill()
        proc.wait(timeout=5)


@posix_only
def test_start_token_does_not_change_with_timezone_or_locale(monkeypatch):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        first = hostos.process_start_token(proc.pid)
        assert first and first.startswith("utc:")
        monkeypatch.setenv("TZ", "Pacific/Kiritimati")
        monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
        assert hostos.process_start_token(proc.pid) == first
    finally:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.parametrize("recorded,current,expected", [
    (None, "utc:x", None),
    ("utc:x", None, None),
    ("", "utc:x", None),
    ("utc:x", "utc:x", True),
    ("utc:x", "utc:y", False),
    ("proc:1", "proc:1", True),
    ("proc:1", "proc:2", False),
    # An older supervisor's untagged lstart text cannot be compared with a tagged read.
    ("Mon Dec 28 10:00:00 2026", "utc:Mon Dec 28 10:00:00 2026", None),
    ("Mon Dec 28 10:00:00 2026", "proc:123", None),
    ("utc:x", "proc:x", None),
    # Two untagged tokens (Windows wmic CreationDate) compare by equality.
    ("20261228100000.000000+000", "20261228100000.000000+000", True),
])
def test_start_tokens_match(recorded, current, expected):
    assert hostos.start_tokens_match(recorded, current) is expected


@posix_only
def test_legacy_start_token_is_compared_by_re_reading_in_rc23s_form():
    """GRPH-3302: an untagged rc23 token is compared by re-reading the start time the way
    rc23 read it. The pure comparison still says unknown cross-format; `read_legacy` turns
    it into a real match (or a proven mismatch).

    Sabotage: drop the `legacy_start_token` branch in `process_identity_match` and the
    match reads unknown instead of True.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        legacy = hostos.legacy_start_token(proc.pid)
        assert legacy and not legacy.startswith(("utc:", "proc:")), legacy
        tagged = hostos.process_start_token(proc.pid)
        assert tagged and tagged.startswith("utc:")
        # The pure helper is unchanged: cross-format is still unknown.
        assert hostos.start_tokens_match(legacy, tagged) is None
        assert hostos.process_identity_match(proc.pid, legacy, tagged, "") is None
        # With the legacy re-read the same instant matches.
        assert hostos.process_identity_match(proc.pid, legacy, tagged, "", read_legacy=True) is True
        # A different untagged token is a proven mismatch, not unknown.
        assert hostos.process_identity_match(
            proc.pid, "Mon Jan  1 00:00:00 2024", tagged, "", read_legacy=True) is False
    finally:
        proc.kill()
        proc.wait(timeout=5)


def _pty_child(cwd: Path, marker: str | None = None):
    """A session leader that HAS a controlling terminal (a person's shell, modelled).

    With `marker`, it carries the child's environment marker — the case where a
    person's shell inherited the marker through a tmux server the child started.

    Returns only after the child has called TIOCSCTTY and written one byte on a
    pipe. Returning at Popen races the caller: `/proc/<pid>/stat` tty_nr (and a
    fast `ps`) still says there is no terminal, and a sweep then signals the
    shell (GRPH-3298).
    """
    import pty
    import select

    master, slave = pty.openpty()
    ready_r, ready_w = os.pipe()
    code = (
        "import fcntl, os, sys, termios, time\n"
        "os.setsid()\n"
        "fcntl.ioctl(int(sys.argv[1]), termios.TIOCSCTTY, 0)\n"
        "os.write(int(sys.argv[2]), b'1')\n"
        "time.sleep(300)\n"
    )
    env = None if marker is None else {**os.environ, hostos.CHILD_MARKER_ENV: marker}
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(slave), str(ready_w)],
            cwd=str(cwd), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(slave, ready_w),
        )
    except Exception:
        os.close(master)
        os.close(slave)
        os.close(ready_r)
        os.close(ready_w)
        raise
    os.close(slave)
    os.close(ready_w)
    try:
        ready, _, _ = select.select([ready_r], [], [], 5)
        got = os.read(ready_r, 1) if ready else b""
    finally:
        os.close(ready_r)
    if got != b"1":
        proc.kill()
        proc.wait(timeout=5)
        os.close(master)
        raise RuntimeError("pty child exited before taking a controlling terminal")
    return proc, master


@posix_only
def test_a_process_with_a_controlling_terminal_is_detected(tmp_path):
    """Sabotage: return from `_pty_child` before reading the readiness byte and
    this is False — the child has not called TIOCSCTTY yet."""
    proc, master = _pty_child(tmp_path)
    try:
        assert hostos.process_has_controlling_tty(proc.pid) is True
    finally:
        os.close(master)
        proc.kill()
        proc.wait(timeout=5)


@posix_only
def test_a_session_leader_without_a_terminal_has_no_controlling_terminal(tmp_path):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"], cwd=str(tmp_path),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **spawn_kwargs(),
    )
    try:
        assert hostos.process_has_controlling_tty(proc.pid) is False
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_a_dead_pid_has_no_readable_controlling_terminal():
    assert hostos.process_has_controlling_tty(999_999_999) is None
