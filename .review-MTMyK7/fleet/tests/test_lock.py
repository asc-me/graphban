"""One supervisor per repository, and telling a crash from a clean exit.

PRD-22 D-h. Every test here is about a way the lock could appear to work while not
binding: contending on the wrong key, refusing forever after a reboot, or acquiring
after a crash so smoothly that nobody notices there are orphaned children.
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

from gbfleet.lock import Holder, RepoLocked, hold
from gbfleet.state import NotARepository, lock_path, repo_key, repo_root, state_root
from gbfleet.hostos import CommandLookup, is_owner_only, user_tag

#: One line, and it names gbfleet first (GRPH-2180). The idle-reclaim tests
#: stop this holder only once its command line is confirmed as gbfleet, and a
#: multi-line `-c` script put `import sys, time` on the line a line-oriented
#: lookup (`wmic /value`) keeps, so the holder could not be confirmed.
HOLD_SCRIPT = (
    "from gbfleet.lock import hold; import sys, time; "
    "held = hold(sys.argv[1], sys.argv[2]); acquired = held.__enter__(); "
    "print(acquired.holder.pid, flush=True); time.sleep(120)"
)


def _spawn_holder(repo: Path, state: Path) -> subprocess.Popen:
    """A real second supervisor, in a real second process."""
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLD_SCRIPT, str(repo), str(state)],
        stdout=subprocess.PIPE,
        text=True,
    )
    line = proc.stdout.readline().strip()
    assert line, "child never reported acquiring the lock"
    proc._reported_pid = int(line)  # type: ignore[attr-defined]
    return proc


# --- the cap is per repository ----------------------------------------------------


def test_a_second_supervisor_on_the_same_repo_refuses_and_names_the_holder(
    git_repo: Path, state: Path
):
    with hold(git_repo, state) as first:
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state):
                pass

    assert exc.value.holder is not None
    assert exc.value.holder.pid == first.holder.pid == os.getpid()
    # The PRD asks for the holder's pid by name, because the alternative is a person
    # deleting a lock file they cannot attribute.
    assert str(first.holder.pid) in str(exc.value)


def test_supervisors_on_different_repos_never_contend(
    git_repo: Path, other_repo: Path, state: Path
):
    with hold(git_repo, state) as a, hold(other_repo, state) as b:
        assert a.path != b.path
        assert a.path.exists() and b.path.exists()


def test_a_linked_worktree_is_the_same_repository(
    git_repo: Path, linked_worktree: Path, state: Path
):
    """The hole D-h exists to close.

    The supervisor's whole job is creating linked worktrees, so a second supervisor
    started from inside one is the likely accident rather than an exotic one. Keyed on
    `--show-toplevel` it would get its own lock, run alongside the first, and
    `--max-workers` would silently become a per-worktree cap.
    """
    assert repo_root(linked_worktree) == repo_root(git_repo)
    assert lock_path(repo_root(linked_worktree), state) == lock_path(
        repo_root(git_repo), state
    )

    with hold(git_repo, state):
        with pytest.raises(RepoLocked):
            with hold(linked_worktree, state):
                pass


def test_the_key_survives_the_ways_one_path_can_be_written(git_repo: Path, tmp_path: Path):
    link = tmp_path / "symlinked"
    link.symlink_to(git_repo)
    assert repo_key(git_repo) == repo_key(Path(str(git_repo) + "/"))
    assert repo_key(git_repo) == repo_key(link)


def test_two_repos_with_the_same_directory_name_get_different_keys(tmp_path: Path):
    """The readable half of the key is the directory name, and checkouts of the same
    project under different parents are the normal case, not a contrived one."""
    a = tmp_path / "one" / "graphban"
    b = tmp_path / "two" / "graphban"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    assert repo_key(a) != repo_key(b)
    assert repo_key(a).startswith("graphban-")


def test_somewhere_that_is_not_a_repository_says_so(tmp_path: Path):
    with pytest.raises(NotARepository):
        repo_root(tmp_path)


# --- telling a crash from a clean exit --------------------------------------------


def test_a_clean_release_leaves_nothing_to_take_over(git_repo: Path, state: Path):
    with hold(git_repo, state) as first:
        path = first.path
    assert path.read_text(encoding="utf-8") == ""

    with hold(git_repo, state) as second:
        assert second.takeover is None


def test_a_killed_supervisor_leaves_a_lock_the_next_one_can_take(
    git_repo: Path, state: Path
):
    """The load-bearing test for 'liveness, not presence'.

    A supervisor is SIGKILLed — no cleanup, no atexit, no chance to release. The next
    supervisor must be able to start (or a reboot leaves the repo locked forever) AND
    must be told it is taking over (or it starts blind beside orphaned children).
    """
    proc = _spawn_holder(git_repo, state)
    dead_pid = proc._reported_pid  # type: ignore[attr-defined]

    with pytest.raises(RepoLocked):
        with hold(git_repo, state):
            pass  # pragma: no cover - the point is that we do not get here

    proc.kill()  # portable: SIGKILL here, TerminateProcess on Windows
    proc.wait(timeout=30)

    with hold(git_repo, state) as taken:
        assert taken.takeover is not None, (
            "acquired after a crash without noticing — a new supervisor would start "
            "blind beside children that are still running"
        )
        assert taken.takeover.holder is not None
        assert taken.takeover.holder.pid == dead_pid
        assert str(dead_pid) in taken.takeover.describe()


def test_an_unreadable_record_still_counts_as_a_takeover(git_repo: Path, state: Path):
    """A partial write is exactly what a crash mid-write leaves behind.

    'We cannot tell who held this' must not collapse into 'nobody held this'. The
    question adoption turns on is whether a fleet may be running unsupervised, and an
    unreadable record answers that yes.
    """
    path = lock_path(repo_root(git_repo), state)
    path.write_text('{"pid": 42, "repo": "/some/pl', encoding="utf-8")

    with hold(git_repo, state) as taken:
        assert taken.takeover is not None
        assert taken.takeover.holder is None
        assert "unreadable" in taken.takeover.describe()


def test_the_holder_record_on_disk_is_the_running_supervisor(git_repo: Path, state: Path):
    with hold(git_repo, state) as acquired:
        record = json.loads(acquired.path.read_text(encoding="utf-8"))
    assert record["pid"] == os.getpid()
    assert record["repo"] == str(repo_root(git_repo))
    assert Holder.parse(json.dumps(record)) is not None


def test_a_lock_held_but_not_yet_written_is_not_reported_as_free(
    git_repo: Path, state: Path
):
    """The window between flock and the record being written is small and real.

    Reporting 'held by nobody' there invites the reader to delete a live lock.
    """
    proc = _spawn_holder(git_repo, state)
    try:
        lock_path(repo_root(git_repo), state).write_text("", encoding="utf-8")
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state):
                pass
        assert exc.value.holder is None
        assert "has not yet written its record" in str(exc.value)
    finally:
        proc.kill()  # portable: SIGKILL here, TerminateProcess on Windows
        proc.wait(timeout=30)


# --- the state directory ----------------------------------------------------------


def test_the_state_directory_is_private_to_this_user(tmp_path: Path, monkeypatch):
    """On Linux /tmp is shared. Not a security boundary (D-k), but two accounts on one
    host must not silently contend for the same lock.

    The temp directory is redirected so the directory is CREATED by this test. Without
    that it asserted against `tempfile.gettempdir()`, a path that survives between runs
    — so once any earlier run had made it private, `mkdir(exist_ok=True)` left it alone
    and the assertion passed whether or not the code still restricted anything.
    Sabotage caught it: removing the restriction entirely kept every test green.

    `user_tag()` rather than `os.getuid()`, which does not exist on Windows — the same
    reason the mode assertions became `is_owner_only`.
    """
    import tempfile as tempfile_mod

    monkeypatch.setattr(tempfile_mod, "gettempdir", lambda: str(tmp_path))

    root = state_root()
    assert root.parent == tmp_path, "the redirect did not take; this proves nothing"
    assert root.name == f"gbfleet-{user_tag()}"
    assert is_owner_only(root)


def test_hold_opens_a_lock_inside_the_restricted_state_directory(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """THE CALL. `test_a_restricted_directory_is_still_usable_by_its_owner` drives
    `restrict_to_owner` directly. Every lock test uses an unrestricted `tmp_path`
    fixture. `_OWNER_ONLY_DIR = 0o600` left those green and `hold()` still
    PermissionError'd (GRPH-600 bounce).
    """
    import tempfile as tempfile_mod

    monkeypatch.setattr(tempfile_mod, "gettempdir", lambda: str(tmp_path))
    root = state_root()

    with hold(git_repo, root) as acquired:
        assert acquired.path.parent == root
        assert acquired.path.exists()
        acquired.path.read_text(encoding="utf-8")


def test_the_lock_file_is_not_world_readable(git_repo: Path, state: Path):
    with hold(git_repo, state) as acquired:
        assert is_owner_only(acquired.path)


def test_being_refused_does_not_disturb_the_holder(git_repo: Path, state: Path):
    """Found by the SIGKILL test above, which is the only place the symptom shows.

    An earlier version emptied the lock file on every exit path, including the one
    where it had just been refused. The refusal still worked, so the lock looked
    correct — but the live holder's record was gone, nothing could name it afterwards,
    and when it eventually crashed its successor found an empty file and reported no
    takeover. Absence reading clean, one process removed from where it was caused.
    """
    with hold(git_repo, state) as first:
        before = first.path.read_text(encoding="utf-8")
        for _ in range(3):
            with pytest.raises(RepoLocked):
                with hold(git_repo, state):
                    pass  # pragma: no cover
        assert first.path.read_text(encoding="utf-8") == before
        assert json.loads(before)["pid"] == os.getpid()


def test_a_pre_existing_lock_file_gets_tightened(git_repo: Path, state: Path):
    """The only case the explicit chmod covers, and the sabotage pass found it untested.

    `os.open(..., 0o600)` already creates at 0600, so on a fresh file the chmod is
    redundant and a test that only ever creates fresh files cannot tell whether it is
    there. It matters when the file already exists — written by an older gbfleet, by a
    different umask, or by hand — because O_CREAT does not change the mode of a file it
    did not create, and a lock file holds a repository path someone may not want
    readable.
    """
    path = lock_path(repo_root(git_repo), state)
    path.write_text("", encoding="utf-8")
    path.chmod(0o644)
    assert not is_owner_only(path), (
        "the precondition did not take: this test needs a file that starts "
        "readable by others, and asserting a POSIX mode literal here is what "
        "made it fail on Windows for a reason unrelated to the lock"
    )

    with hold(git_repo, state) as acquired:
        assert is_owner_only(acquired.path)


# --- GRPH-881: gbfleet mcp attaches read-only when the lock is held -----------------


MCP_ATTACH_SCRIPT = """
import json, subprocess, sys, os

# Send initialize to gbfleet mcp via stdin, read the reply from stdout.
proc = subprocess.Popen(
    # `--project` is named (GRPH-2688): without one `mcp` asks the server which project this
    # checkout is, and this server answers nothing. Attaching under a held lock is the subject.
    [sys.executable, "-m", "gbfleet.cli", "mcp",
     "--repo", sys.argv[1], "--server", "http://127.0.0.1:1", "--project", "test"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, env={**os.environ, "GBFLEET_API_KEY": "test-key",
                    # GRPH-1011: `mcp` sweeps the state directory at startup now, and a
                    # conftest monkeypatch cannot reach a subprocess. An empty TMPDIR is
                    # what keeps this from reaping the developer's real abandoned
                    # worktrees — nothing on a CI runner, 1.4 GB on the machine the item
                    # was measured on. All three names because Windows reads TMP/TEMP.
                    "TMPDIR": sys.argv[2], "TMP": sys.argv[2], "TEMP": sys.argv[2]},
)
init_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\\n"
# GRPH-2478: no wall-clock budget here. The event this waits on is `mcp` answering and
# exiting once stdin closes; a `timeout=10` raised TimeoutExpired on a loaded Windows shard
# (interpreter start, imports, and a refused connect to 127.0.0.1:1 that Windows retries
# for about two seconds), which killed this script before its one print — the test then
# read an empty stdout. A real hang is caught by pytest-timeout, which names the test.
stdout, stderr = proc.communicate(init_msg)
# Write the exit code and stdout for the test to read.
print(json.dumps({"exit_code": proc.returncode, "stdout": stdout, "stderr": stderr}))
"""


def _last_line(text: str) -> str:
    """The last non-blank line of a subprocess's stderr: for a Python process that died,
    the exception; for `gbfleet mcp`, the last thing it said it was doing."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else "<empty>"


def test_mcp_initialize_succeeds_while_another_supervisor_holds_the_repo(
    git_repo: Path, state: Path
):
    """THE load-bearing test (GRPH-881). With a live holder, send MCP `initialize` on
    stdin and assert a JSON-RPC result (protocolVersion + serverInfo) on stdout, exit 0
    after stdin closes. If initialize still exits 3 under a held lock, this test fails.
    """
    subprocess_state = state.parent / "subprocess-state"
    subprocess_state.mkdir()
    # GRPH-2478: the holder must hold the lock `mcp` will look for. `mcp` takes no state
    # argument; with TMPDIR/TMP/TEMP pointed at `subprocess_state` it resolves
    # `state_root()` to `subprocess_state/gbfleet-<user>`. A holder on the `state` fixture
    # locked a different file, so `mcp` acquired its own lock and served as a full
    # supervisor — the attach path this test is named for never ran, and its sabotage
    # (exit 3 under a held lock) passed.
    holder_state = subprocess_state / f"gbfleet-{user_tag()}"
    holder_state.mkdir()
    holder = _spawn_holder(git_repo, holder_state)
    try:
        # No `timeout=` (GRPH-2478): see MCP_ATTACH_SCRIPT. pytest-timeout is the ceiling.
        result = subprocess.run(
            [sys.executable, "-c", MCP_ATTACH_SCRIPT, str(git_repo),
             str(subprocess_state)],
            capture_output=True, text=True,
            cwd=str(git_repo),
        )
        out_lines = result.stdout.strip().splitlines()
        # The cause goes on the FIRST line of each message below. A CI bounce carries only
        # pytest's one-line `FAILED <id> - <first line>` back to a seat that cannot read the
        # job log, so a cause printed after a newline never arrives (GRPH-2478).
        assert out_lines, (
            f"the attach script printed nothing on stdout: exit {result.returncode}, "
            f"stderr ends {_last_line(result.stderr)!r}\n{result.stderr}")
        data = json.loads(out_lines[-1])
        assert data["exit_code"] == 0, (
            f"gbfleet mcp exited {data['exit_code']}, stderr ends "
            f"{_last_line(data['stderr'])!r}\n{data['stderr']}")
        assert "attached read-only" in data["stderr"], (
            "gbfleet mcp did not attach to the holder (stderr ends "
            f"{_last_line(data['stderr'])!r}): it took a lock of its own, so this test "
            f"did not exercise GRPH-881.\n{data['stderr']}")
        # Parse the JSON-RPC reply from stdout.
        lines = [l for l in data["stdout"].strip().splitlines() if l.strip()]
        assert lines, (
            "no JSON-RPC reply on stdout — initialize was never answered; gbfleet mcp "
            f"exited 0 and its stderr ends {_last_line(data['stderr'])!r}\n{data['stderr']}")
        reply = json.loads(lines[0])
        assert reply.get("result", {}).get("protocolVersion"), (
            f"no protocolVersion in reply: {reply}")
        assert reply["result"]["serverInfo"]["name"] == "gbfleet"
    finally:
        holder.terminate()
        holder.wait(timeout=5)


def test_a_second_drain_on_the_same_repo_still_exits_3(
    git_repo: Path, state: Path
):
    """Two `gbfleet up`/`until` on the same clone still refuse at startup.
    Do not weaken drain-vs-drain (PRD-22 D-h).
    """
    with hold(git_repo, state):
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state):
                pass
    assert exc.value.holder is not None


# --- GRPH-1011: holding the lock for the length of a tidy-up pass ---------------------


def test_sweep_hold_answers_free_locked_and_unknown_separately(
    git_repo: Path, state: Path, tmp_path: Path
):
    """`free` and `locked` are the kernel's two answers. `unknown` is the third, and it
    must not collapse into `free`: a sweep that read "I could not ask" as "nobody is
    here" would delete a live supervisor's worktrees, while collapsing it into `locked`
    would leave the report unable to say which of the two happened.

    Sabotage: yield `LockState("free")` from `sweep_hold`'s except branch; the third
    assertion fails.
    """
    from gbfleet.lock import LockState, sweep_hold

    guard = lock_path(repo_root(git_repo), state)

    # No lock file at all is the ordinary free case, and it is free because the kernel
    # released the flock when the last holder exited — not because the file is missing a
    # pid we could have misread as live.
    with sweep_hold(guard) as free:
        assert free.state == "free" and free.free, free
        assert "no supervisor" in free.describe()

    with hold(git_repo, state) as acquired:
        with sweep_hold(guard) as held:
            assert held.state == "locked" and not held.free, held
            assert held.holder is not None and held.holder.pid == acquired.holder.pid
            assert str(acquired.holder.pid) in held.describe()

    # A lock file that cannot be opened at all. A directory is how that happens without
    # depending on a permission the suite cannot rely on.
    wedged = tmp_path / "wedged.lock"
    wedged.mkdir()
    with sweep_hold(wedged) as unknown:
        assert unknown.state == "unknown" and not unknown.free, unknown
        assert unknown.why, "an unanswerable question still has to say it was asked"

    # Held, with a record we cannot name — the partial write a crash leaves behind. Said
    # without "nobody" in it, because a report reading "nobody holds this" is an
    # invitation to delete a live lock (the same reason `RepoLocked` refuses to guess).
    # Constructed rather than provoked: `hold` overwrites the record as it acquires, so
    # nothing reachable from a test is both held and unreadable for longer than the
    # write itself.
    nameless = LockState("locked")
    assert not nameless.free
    assert "nobody" not in nameless.describe()
    assert "not finished writing its record" in nameless.describe(), nameless.describe()


def test_a_dead_pid_in_the_lock_file_is_not_a_held_lock(git_repo: Path, state: Path):
    """The measurement `gc` rests on (GRPH-1011). The pid in the file is for the error
    message, not for the decision: the flock lives on an open descriptor and the kernel
    dropped it when that process exited, however it exited. A sweep that read a leftover
    pid as a live holder would skip exactly the repositories it exists to clean.

    Sabotage: make `sweep_hold` answer `locked` when the file names a pid; this fails.
    """
    from gbfleet.lock import sweep_hold

    path = lock_path(repo_root(git_repo), state)
    path.write_text(json.dumps({
        "pid": 999_999_999, "repo": str(repo_root(git_repo)),
        "acquired_at": "2026-09-27T00:00:00+00:00", "version": "test",
    }), encoding="utf-8")
    try:
        with sweep_hold(path) as answer:
            assert answer.state == "free", answer
            assert answer.free
    finally:
        path.unlink(missing_ok=True)


def test_sweep_hold_writes_no_holder_record_of_its_own(git_repo: Path, state: Path):
    """A sweep is not a supervisor, so it must not look like one in the lock file.

    What is written there is how the NEXT supervisor tells a crash from a clean shutdown,
    and a crash is what makes it adopt rather than start blind beside a fleet (GRPH-599).
    A pass that wrote itself in — or merely truncated on the way out, which is what `hold`
    does — would erase that, and every symptom of the loss is a lock that appears to work.

    Sabotage: truncate and write a `Holder` in `sweep_hold` the way `hold` does; the
    record asserted on here is gone and the takeover below is never reported.
    """
    from gbfleet.lock import sweep_hold

    path = lock_path(repo_root(git_repo), state)
    crashed = Holder(
        pid=424242, repo=str(repo_root(git_repo)),
        acquired_at="2026-09-27T00:00:00+00:00", version="test")
    path.write_text(crashed.as_json(), encoding="utf-8")

    with sweep_hold(path) as answer:
        assert answer.free, answer
        assert path.read_text(encoding="utf-8") == crashed.as_json()
        # What a supervisor starting during the sweep sees and hears. The refusal is the
        # existing one, and it names the record the file actually holds rather than
        # inventing a holder — see `sweep_hold` for why that is the honest answer.
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state):
                pass
        assert exc.value.holder is not None
        assert exc.value.holder.pid == crashed.pid

    assert path.read_text(encoding="utf-8") == crashed.as_json(), (
        "the pass left something of itself in the lock file")
    with hold(git_repo, state) as acquired:
        assert acquired.takeover is not None, "the crash was erased by a tidy-up pass"
        assert acquired.takeover.holder is not None
        assert acquired.takeover.holder.pid == crashed.pid


# --- GRPH-1056: name the holder's age, and reclaim a live idle one ------------------


_OLD = "2020-01-01T00:00:00+00:00"


def _age_lock(path: Path, when: str = _OLD) -> None:
    record = json.loads(path.read_text(encoding="utf-8"))
    record["acquired_at"] = when
    record["touched_at"] = when
    path.write_text(json.dumps(record), encoding="utf-8")


def test_the_refusal_names_the_holders_pid_and_age(git_repo: Path, state: Path):
    """The field report was a lock held for 22h with no age in the refusal.

    Pid was already there. Age is the half a person needs in order to decide
    whether the holder is a wave or a session they forgot. Sabotage: drop
    `held for` from `describe_holder`; this fails.
    """
    with hold(git_repo, state) as first:
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state):
                pass
    said = str(exc.value)
    assert str(first.holder.pid) in said
    assert "held for" in said
    assert "Idle takeover waits" in said
    assert "4h 0m" in said, said


def test_an_idle_live_holder_is_stopped_and_the_lock_is_taken(
    git_repo: Path, state: Path
):
    """THE load-bearing test (GRPH-1056). A live process past the idle threshold
    is not a dead one, so flock alone never releases it. The next supervisor
    stops that process and reports an idle takeover, not a crash.

    Sabotage: make `_try_reclaim_idle` return `(False, "")`; this raises
    `RepoLocked` and the assertion on `takeover` fails.

    Flaked on Windows once (GRPH-2000): the lock was asked for exactly once,
    right after the holder's pid left the process list, and Windows drops a
    dead process's byte-range lock during teardown, which can come later.
    `hold` now polls for the lock itself; the test below pins that ordering
    on every platform.
    """
    proc = _spawn_holder(git_repo, state)
    try:
        path = lock_path(repo_root(git_repo), state)
        _age_lock(path)
        with hold(git_repo, state, idle_after=60) as taken:
            assert taken.takeover is not None, "an idle holder was treated as a fresh lock"
            assert taken.takeover.because == "idle"
            assert taken.takeover.holder is not None
            assert taken.takeover.holder.pid == proc._reported_pid  # type: ignore[attr-defined]
            assert "idle" in taken.takeover.describe()
            assert str(proc._reported_pid) in taken.takeover.describe()  # type: ignore[attr-defined]
        proc.wait(timeout=5)
        assert proc.returncode is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_an_idle_takeover_waits_for_the_lock_to_come_free_after_the_pid_goes(
    git_repo: Path, state: Path, monkeypatch
):
    """The Windows ordering, reproduced everywhere (GRPH-2000).

    The holder is stopped and its pid is gone, but the lock is still held for a
    few more polls: Windows releases a dead process's byte-range lock during
    teardown, which can trail `taskkill` and `tasklist`. `hold` has to keep
    asking for the lock until its deadline, not ask once and refuse.

    Sabotage: set `RECLAIM_WAIT_SECONDS` to 0, so the lock is asked for once;
    this raises `RepoLocked`.
    """
    import gbfleet.lock as lock_mod

    real_lock = lock_mod.lock_exclusive
    real_end = lock_mod.end_pid
    stopped = {"yes": False, "refused": 0}
    # Refuse a fixed NUMBER of asks after the stop, not a span of time: how
    # long the pid-gone wait takes depends on the runner, and a time window
    # can close before `hold` asks at all, so the lag never happens.
    lag_asks = 3

    def end_pid(pid: int) -> None:
        real_end(pid)
        stopped["yes"] = True

    def lagging_lock(fd: int) -> None:
        # For the first few asks after the stop, answer as the kernel still
        # holding the dead process's lock would.
        if stopped["yes"] and stopped["refused"] < lag_asks:
            stopped["refused"] += 1
            raise lock_mod.AlreadyLocked(13, "lock held by another process")
        real_lock(fd)

    monkeypatch.setattr(lock_mod, "end_pid", end_pid)
    monkeypatch.setattr(lock_mod, "lock_exclusive", lagging_lock)
    proc = _spawn_holder(git_repo, state)
    try:
        _age_lock(lock_path(repo_root(git_repo), state))
        with hold(git_repo, state, idle_after=60) as taken:
            assert taken.takeover is not None
            assert taken.takeover.because == "idle"
            assert taken.takeover.holder.pid == proc._reported_pid  # type: ignore[attr-defined]
        assert stopped["refused"] == lag_asks, "the lag never happened; this test proved nothing"
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_a_live_holder_inside_the_idle_window_is_kept(git_repo: Path, state: Path):
    proc = _spawn_holder(git_repo, state)
    try:
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state, idle_after=3600):
                pass
        assert exc.value.holder is not None
        assert exc.value.holder.pid == proc._reported_pid  # type: ignore[attr-defined]
        assert "held for" in str(exc.value)
        assert proc.poll() is None, "a holder inside the window was stopped"
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_idle_takeover_does_not_stop_the_process_that_is_asking(
    git_repo: Path, state: Path
):
    """The record's pid is this process. Reclaiming it would kill the caller
    before it could raise, and the repository would have no supervisor at all.
    """
    with hold(git_repo, state) as first:
        record = json.loads(first.path.read_text(encoding="utf-8"))
        record["acquired_at"] = _OLD
        record["touched_at"] = _OLD
        record["pid"] = os.getpid()
        first.path.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state, idle_after=0):
                pass
        assert exc.value.holder is not None
        assert exc.value.holder.pid == os.getpid()
        assert "left running" not in str(exc.value)


def test_an_unconfirmed_command_is_not_stopped(
    git_repo: Path, state: Path, monkeypatch
):
    """A recycled pid that happens to be alive is not a licence to kill it.
    'Could not confirm gbfleet' has to be said: silence there reads as a
    holder the operator must go and stop by hand, which is the bug.
    """
    monkeypatch.setattr(
        "gbfleet.lock.lookup_process_command",
        lambda pid: CommandLookup("python -c unrelated"),
    )
    proc = _spawn_holder(git_repo, state)
    try:
        _age_lock(lock_path(repo_root(git_repo), state))
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state, idle_after=0):
                pass
        assert "left running" in str(exc.value)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_a_pid_that_does_not_have_the_lock_open_is_not_stopped(
    git_repo: Path, state: Path, monkeypatch
):
    """The sweep case from the other side: the flock is held, the record names
    a pid, and that pid is not who holds the file. Stopping it would kill a
    bystander. `False` (we looked, it does not) is not `None` (we could not look).
    """
    monkeypatch.setattr("gbfleet.lock.pid_has_path_open", lambda pid, path: False)
    proc = _spawn_holder(git_repo, state)
    try:
        _age_lock(lock_path(repo_root(git_repo), state))
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state, idle_after=0):
                pass
        assert "does not have the lock file open" in str(exc.value)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_probe_does_not_stop_an_idle_holder(git_repo: Path, state: Path):
    """`doctor` calls `probe`. A check that reclaimed the lock would be a
    check that changed the thing it was asked to look at.
    """
    from gbfleet.lock import probe

    proc = _spawn_holder(git_repo, state)
    try:
        _age_lock(lock_path(repo_root(git_repo), state))
        with pytest.raises(RepoLocked) as exc:
            probe(git_repo, state)
        assert "held for" in str(exc.value)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_an_old_dead_record_under_a_sweep_is_not_taken_over(
    git_repo: Path, state: Path
):
    """Sabotage: treat any record older than the threshold as reclaimable even
    when its pid is dead. `hold` would then steal the sweep's flock and this
    stops raising.
    """
    from gbfleet.lock import sweep_hold

    path = lock_path(repo_root(git_repo), state)
    path.write_text(json.dumps({
        "pid": 999_999_999, "repo": str(repo_root(git_repo)),
        "acquired_at": _OLD, "touched_at": _OLD, "version": "test",
    }), encoding="utf-8")
    try:
        with sweep_hold(path):
            with pytest.raises(RepoLocked) as exc:
                with hold(git_repo, state, idle_after=0):
                    pass
            assert exc.value.holder is not None
            assert exc.value.holder.pid == 999_999_999
        assert "999999999" in path.read_text(encoding="utf-8")
    finally:
        path.unlink(missing_ok=True)


def test_touch_is_what_a_later_refusal_reads(git_repo: Path, state: Path):
    with hold(git_repo, state) as acquired:
        time.sleep(1.1)
        acquired.touch()
        record = json.loads(acquired.path.read_text(encoding="utf-8"))
        assert record["touched_at"] != record["acquired_at"]
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state):
                pass
        assert "idle for" in str(exc.value)
        assert str(acquired.holder.pid) in str(exc.value)


def test_an_mcp_tick_touches_only_while_a_child_is_running(
    git_repo: Path, state: Path, monkeypatch
):
    """THE CALL. `touch` on every tick would make a forgotten `mcp` look busy
    for as long as the process lived, which is the defect. Sabotage: touch
    unconditionally in `Fleet.tick`; the first assertion fails.
    """
    from types import SimpleNamespace

    from gbfleet.mcp import Fleet

    monkeypatch.setattr("gbfleet.mcp.watch_tick", lambda *a, **k: None)
    monkeypatch.setattr("gbfleet.mcp.adopt_mod.persist", lambda *a, **k: None)

    with hold(git_repo, state) as acquired:
        _age_lock(acquired.path)
        fleet = Fleet(
            repo=repo_root(git_repo), workspace=git_repo, client=None,
            launch_for=lambda *a, **k: None, lock=acquired, children=[],
        )
        fleet.tick()
        assert json.loads(acquired.path.read_text(encoding="utf-8"))["touched_at"] == _OLD

        fleet.children.append(SimpleNamespace(running=True))
        fleet.tick()
        assert json.loads(acquired.path.read_text(encoding="utf-8"))["touched_at"] != _OLD


def test_a_tool_call_marks_the_holder_active_and_a_listing_does_not(
    git_repo: Path, state: Path
):
    """A client polls `tools/list` on a session nobody is driving. Counting
    that as work would keep a forgotten supervisor's lock forever.
    """
    from gbfleet.mcp import Fleet, handle

    with hold(git_repo, state) as acquired:
        _age_lock(acquired.path)
        fleet = Fleet(
            repo=repo_root(git_repo), workspace=git_repo, client=None,
            launch_for=lambda *a, **k: None, lock=acquired,
        )
        handle(fleet, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert json.loads(acquired.path.read_text(encoding="utf-8"))["touched_at"] == _OLD

        handle(fleet, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "ps", "arguments": {}},
        })
        assert json.loads(acquired.path.read_text(encoding="utf-8"))["touched_at"] != _OLD


def test_windows_reads_the_command_line_without_wmic(monkeypatch):
    """GRPH-1056 on Windows: `wmic` is gone from current images, and the lookup
    answering None left every idle holder running there. The CIM query through
    PowerShell has to be what answers, and `wmic` only a fallback.
    """
    from gbfleet import hostos

    seen: list[str] = []

    def fake_run(argv, **kwargs):
        seen.append(argv[0])
        if argv[0] == "wmic":
            raise FileNotFoundError("wmic")
        return subprocess.CompletedProcess(argv, 0, stdout="python -c gbfleet\r\n", stderr="")

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_windows_native_command_line", lambda pid: (None, None))
    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    assert hostos.process_command(4242) == "python -c gbfleet"
    assert seen == ["powershell"]


def test_windows_falls_back_to_wmic_when_powershell_cannot_answer(monkeypatch):
    from gbfleet import hostos

    def fake_run(argv, **kwargs):
        if argv[0] == "powershell":
            raise FileNotFoundError("powershell")
        return subprocess.CompletedProcess(
            argv, 0, stdout="\r\n\r\nCommandLine=gbfleet mcp\r\n\r\n", stderr=""
        )

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_windows_native_command_line", lambda pid: (None, None))
    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    assert hostos.process_command(4242) == "gbfleet mcp"


def test_the_test_holder_names_gbfleet_on_the_first_line_of_its_command():
    """GRPH-2180: the holder the idle-reclaim tests stop has to be confirmable
    as gbfleet by any lookup, including one that reads a single line.
    """
    assert "\n" not in HOLD_SCRIPT
    assert HOLD_SCRIPT.startswith("from gbfleet")


def test_windows_asks_again_when_the_first_lookup_answers_nothing(monkeypatch):
    """GRPH-2180: on a loaded Windows runner the CIM query answered empty once,
    `wmic` is gone, and the lookup answered None for a live gbfleet holder, so
    the idle reclaim left it running. One empty answer is not the answer.

    Sabotage: set `WINDOWS_COMMAND_LOOKUP_ROUNDS` to 1; this answers None.
    """
    from gbfleet import hostos

    asks = {"powershell": 0}

    def fake_run(argv, **kwargs):
        if argv[0] == "wmic":
            raise FileNotFoundError("wmic")
        asks["powershell"] += 1
        if asks["powershell"] == 1:
            return subprocess.CompletedProcess(argv, 0, stdout="\r\n", stderr="")
        return subprocess.CompletedProcess(
            argv, 0, stdout="python -c from gbfleet.lock import hold\r\n", stderr="")

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_windows_native_command_line", lambda pid: (None, None))
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_PAUSE", 0)
    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    assert "gbfleet" in (hostos.process_command(4242) or "")
    assert asks["powershell"] == 2


def test_windows_still_answers_none_when_every_ask_is_empty(monkeypatch):
    """Asking again is bounded, and "could not look" stays None, so the
    caller still refuses to stop a process it could not confirm.
    """
    from gbfleet import hostos

    calls: list[str] = []

    def fake_run(argv, **kwargs):
        calls.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_windows_native_command_line", lambda pid: (None, None))
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_PAUSE", 0)
    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    assert hostos.process_command(4242) is None
    assert len(calls) == 2 * hostos.WINDOWS_COMMAND_LOOKUP_ROUNDS


def test_wmic_keeps_every_line_of_a_multi_line_command(monkeypatch):
    """`wmic /value` prints a `python -c` script's newlines as they are; the
    value is all of it, not the `CommandLine=` line alone (GRPH-2180).
    """
    from gbfleet import hostos

    def fake_run(argv, **kwargs):
        if argv[0] == "powershell":
            raise FileNotFoundError("powershell")
        return subprocess.CompletedProcess(
            argv, 0,
            stdout="\r\n\r\nCommandLine=python -c \"\r\nimport sys\r\n"
                   "from gbfleet.lock import hold\r\n\"\r\n\r\n",
            stderr="",
        )

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_windows_native_command_line", lambda pid: (None, None))
    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    command = hostos.process_command(4242) or ""
    assert command.startswith("python -c")
    assert "gbfleet" in command


def test_a_closed_lock_file_is_said_even_when_the_command_cannot_be_read(
    git_repo: Path, state: Path, monkeypatch
):
    """The Windows failure from the other side: the command lookup answering
    None must not hide 'we looked, and it does not hold the file'.
    """
    monkeypatch.setattr(
        "gbfleet.lock.lookup_process_command",
        lambda pid: CommandLookup(None, ("powershell timed out",)),
    )
    monkeypatch.setattr("gbfleet.lock.pid_has_path_open", lambda pid, path: False)
    proc = _spawn_holder(git_repo, state)
    try:
        _age_lock(lock_path(repo_root(git_repo), state))
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state, idle_after=0):
                pass
        assert "does not have the lock file open" in str(exc.value)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_windows_lookup_records_why_every_ask_failed(monkeypatch):
    """Every failed Windows lookup keeps its reason (GRPH-3724).

    Sabotage: collapse the failure categories into one string; at least one of
    these assertions fails. Sabotage: return text on a failed ask; `command`
    is not None.
    """
    from gbfleet import hostos

    answers = iter([
        subprocess.TimeoutExpired(["powershell"], 30),
        subprocess.CompletedProcess(["wmic"], 5, stdout="", stderr=""),
        FileNotFoundError("powershell"),
        subprocess.CompletedProcess(["wmic"], 0, stdout="\r\n", stderr=""),
    ])

    def fake_run(argv, **kwargs):
        answer = next(answers)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(hostos, "_windows_native_command_line", lambda pid: (None, None))
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_ROUNDS", 2)
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_PAUSE", 0)
    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    lookup = hostos.lookup_process_command(4242)
    assert lookup.command is None
    said = lookup.failure_summary()
    assert "powershell timed out" in said
    assert "wmic exited non-zero" in said
    assert "powershell could not start" in said
    assert "wmic answered empty" in said


def test_windows_native_lookup_answers_without_starting_powershell(monkeypatch):
    """The kernel query is tried before PowerShell (GRPH-3724), so the named
    idle-takeover tests no longer depend on a PowerShell start time on a loaded
    Windows runner.

    Sabotage: remove the native attempt; this raises AssertionError.
    """
    from gbfleet import hostos

    monkeypatch.setattr(hostos, "WINDOWS", True)
    monkeypatch.setattr(
        hostos, "_windows_native_command_line",
        lambda pid: ("python -c from gbfleet.lock import hold", None),
    )

    def boom(*args, **kwargs):
        raise AssertionError("process_command started a subprocess")

    monkeypatch.setattr(hostos.subprocess, "run", boom)
    assert "gbfleet" in (hostos.process_command(4242) or "")


def _wire_windows_lookup_into_lock(monkeypatch):
    """Let the lock's lookup run Windows's path on any host, without making
    the lock's own liveness and release calls use Windows branches."""
    from gbfleet import hostos
    import gbfleet.lock as lock_mod

    def windows_lookup(pid: int):
        was_windows = hostos.WINDOWS
        hostos.WINDOWS = True
        try:
            return hostos.lookup_process_command(pid)
        finally:
            hostos.WINDOWS = was_windows

    monkeypatch.setattr(lock_mod, "lookup_process_command", windows_lookup)
    monkeypatch.setattr(hostos, "_windows_native_command_line", lambda pid: (None, None))


def test_the_refusal_names_why_a_windows_lookup_failed_and_leaves_the_holder_running(
    git_repo: Path, state: Path, monkeypatch
):
    """Acceptance (GRPH-3724): an unreadable command line names why each lookup
    failed and still never stops the holder."""
    from gbfleet import hostos

    _wire_windows_lookup_into_lock(monkeypatch)
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_ROUNDS", 2)
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_PAUSE", 0)
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if argv and argv[0] == "powershell":
            raise subprocess.TimeoutExpired(argv, 30)
        if argv and argv[0] == "wmic":
            return subprocess.CompletedProcess(argv, 3, stdout="", stderr="")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    proc = _spawn_holder(git_repo, state)
    try:
        _age_lock(lock_path(repo_root(git_repo), state))
        with pytest.raises(RepoLocked) as exc:
            with hold(git_repo, state, idle_after=0):
                pass
        said = str(exc.value)
        assert "left running" in said
        assert said.count("powershell timed out") == 2
        assert said.count("wmic exited non-zero") == 2
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_a_windows_lookup_that_fails_at_first_and_then_answers_allows_the_takeover(
    git_repo: Path, state: Path, monkeypatch
):
    """Acceptance (GRPH-3724): one failed lookup is retried, and an answer that
    names gbfleet still allows the takeover."""
    from gbfleet import hostos

    _wire_windows_lookup_into_lock(monkeypatch)
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_ROUNDS", 2)
    monkeypatch.setattr(hostos, "WINDOWS_COMMAND_LOOKUP_PAUSE", 0)
    real_run = subprocess.run
    asks = {"powershell": 0}

    def fake_run(argv, **kwargs):
        if argv and argv[0] == "powershell":
            asks["powershell"] += 1
            if asks["powershell"] == 1:
                raise subprocess.TimeoutExpired(argv, 30)
            return subprocess.CompletedProcess(
                argv, 0, stdout="python -c from gbfleet.lock import hold\r\n", stderr="",
            )
        if argv and argv[0] == "wmic":
            raise FileNotFoundError("wmic")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(hostos.subprocess, "run", fake_run)
    proc = _spawn_holder(git_repo, state)
    try:
        _age_lock(lock_path(repo_root(git_repo), state))
        with hold(git_repo, state, idle_after=0) as taken:
            assert taken.takeover is not None
            assert taken.takeover.because == "idle"
        assert asks["powershell"] == 2
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
