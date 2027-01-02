"""GRPH-2728: a read-only `gbfleet mcp` re-tries the lock on a write.

Attach mode used to be decided once, at startup, and every later spawn repeated
the holder recorded then. That holder can have exited — the flock is free, the
file may name a different pid — and the refusal still quoted the snapshot.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from gbfleet.hostos import WINDOWS, who_holds_file_check
from gbfleet.lock import RECLAIM_WAIT_SECONDS, Holder, RepoLocked, hold, probe, release, sweep_hold
from gbfleet.mcp import Fleet
from gbfleet.state import lock_path, state_root

from tests.test_lock import _spawn_holder
from tests.test_mcp import _call, _value
from tests.test_supervisor import _factory, _server

#: Not a pid this machine is using, and not a substring of the dead-pid fixture
#: below. The attach-time snapshot. A refusal that still quotes it fails.
_SNAPSHOT = 111_111_111
#: In the lock file while some other process holds the flock.
_DEAD = 999_999_999


def _attached(git_repo: Path, tmp_path: Path, scripts, holder: Holder | None) -> Fleet:
    workspace = tmp_path / "ws"
    return Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_until_released", adapter=name
        ),
        attached_holder=holder,
        attached=True,
    )


def _snapshot(git_repo: Path) -> Holder:
    return Holder(
        pid=_SNAPSHOT, repo=str(git_repo),
        acquired_at="2026-11-17T20:55:48+00:00", version="0.18.22",
    )


def _wait_until_free(repo: Path) -> None:
    """The flock drops when the holder exits; on Windows that can trail the pid.

    `probe` takes the lock only to ask, and closes its descriptor before
    returning, so the next `acquire` is the one that keeps it. Waiting here,
    rather than retrying spawn, is the real release (GRPH-2000) — a spawn that
    never re-checks keeps refusing after the lock is free, and this wait does
    not hide that.
    """
    deadline = time.monotonic() + RECLAIM_WAIT_SECONDS
    while True:
        try:
            probe(repo)
            return
        except RepoLocked:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _drop(fleet: Fleet) -> None:
    if fleet.releases_lock and fleet.lock is not None:
        release(fleet.lock)
        fleet.releases_lock = False


def test_spawn_retakes_the_lock_after_the_holder_exits(
    git_repo: Path, tmp_path: Path, scripts
):
    """The holder is alive when this supervisor attaches, then exits.

    While it is alive, spawn refuses naming THAT pid and says it is alive —
    not the pid recorded at attach. Once it has exited and the flock is free,
    spawn takes the lock and the child starts. `ps` in between does not: a
    read is not a reason to become the supervisor.

    Sabotage: make `_claim_for_write` return without calling `acquire`, or
    build the refusal from `fleet.attached_holder`. The first spawn keeps
    naming the snapshot, and the second stays a read-only tool error.
    """
    assert str(_SNAPSHOT) not in str(git_repo)
    fleet = _attached(git_repo, tmp_path, scripts, _snapshot(git_repo))
    # The default state directory: `acquire(fleet.repo)` takes no state argument,
    # and a holder parked on the `state` fixture locks a different file.
    proc = _spawn_holder(git_repo, state_root())
    holder_pid = proc._reported_pid  # type: ignore[attr-defined]
    child_pid = None
    try:
        refused = _call(fleet, "spawn", enrolment_code="WORKER-1")
        assert refused["isError"] is True
        msg = refused["content"][0]["text"]
        assert "read-only" in msg
        assert str(holder_pid) in msg
        assert str(_SNAPSHOT) not in msg, msg
        assert f"pid {holder_pid} is alive" in msg
        assert "PRD-22 D-h" in msg
        assert fleet.attached is True

        proc.kill()
        proc.wait(timeout=5)
        _wait_until_free(git_repo)

        listing = _value(_call(fleet, "ps"))
        assert listing["children"] == []
        assert fleet.attached is True, "ps took the lock; only a write may"
        assert fleet.lock is None

        taken = _call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1")
        assert taken.get("isError") is not True, taken["content"][0]["text"]
        described = _value(taken)
        child_pid = described["pid"]
        assert described["running"] is True, [
            (c.process.returncode, c.tail()) for c in fleet.children
        ]
        assert fleet.attached is False
        assert fleet.attached_holder is None
        assert fleet.lock is not None
        assert fleet.lock.holder.pid == os.getpid()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child_pid is not None:
            _call(fleet, "stop", pid=child_pid)
        _drop(fleet)


def test_a_dead_holder_pid_with_the_flock_still_taken_names_the_open_file_check(
    git_repo: Path, tmp_path: Path, scripts
):
    """The pid in the file is gone and something else still holds the flock.

    A sweep does this: it locks and writes no record of its own, so the file
    still names a supervisor that already exited. The refusal says that pid is
    not alive, that the lock is still held, and names the command that shows
    who has the file open. It does not name the attach-time snapshot.

    Sabotage: drop the liveness sentence, or quote `attached_holder`. This
    fails. On POSIX the command is `lsof <lock path>`.
    """
    assert str(_SNAPSHOT) not in str(git_repo)
    path = lock_path(git_repo)
    path.write_text(json.dumps({
        "pid": _DEAD, "repo": str(git_repo),
        "acquired_at": "2026-11-17T20:55:48+00:00", "version": "0.18.22",
    }), encoding="utf-8")
    fleet = _attached(git_repo, tmp_path, scripts, _snapshot(git_repo))
    try:
        with sweep_hold(path):
            refused = _call(fleet, "spawn", enrolment_code="WORKER-1")
        assert refused["isError"] is True
        msg = refused["content"][0]["text"]
        assert str(_DEAD) in msg
        assert str(_SNAPSHOT) not in msg, msg
        assert f"pid {_DEAD} is not alive" in msg
        assert "the lock is still held" in msg
        check = who_holds_file_check(path)
        assert check in msg, msg
        if not WINDOWS:
            assert check == f"lsof {path}"
        assert "read-only" in msg
        assert fleet.attached is True
        assert fleet.lock is None
    finally:
        _drop(fleet)
        path.unlink(missing_ok=True)


def test_a_held_lock_is_read_from_the_file_this_process_did_not_start_with(
    git_repo: Path, tmp_path: Path, scripts
):
    """Same process, two records: the snapshot says one pid, the file says another.

    `hold` rewrites the file as it acquires, so the current holder is this
    process and it is alive. The snapshot must not appear. Sabotage: format
    the refusal from `attached_holder` and the snapshot pid is what spawn says.
    """
    assert str(_SNAPSHOT) not in str(git_repo)
    fleet = _attached(git_repo, tmp_path, scripts, _snapshot(git_repo))
    try:
        with hold(git_repo):
            refused = _call(fleet, "spawn", enrolment_code="WORKER-1")
        assert refused["isError"] is True
        msg = refused["content"][0]["text"]
        assert str(os.getpid()) in msg
        assert f"pid {os.getpid()} is alive" in msg
        assert str(_SNAPSHOT) not in msg, msg
        assert fleet.attached is True
    finally:
        _drop(fleet)
