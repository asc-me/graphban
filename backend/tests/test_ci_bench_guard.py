"""The CI bench guard ends a stuck bench's whole tree and spares other runners (GRPH-3542)."""
from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import time

GUARD = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "ci_bench_guard.py"

# Starts a child, which starts a grandchild; each reports its pid; none exits.
STAND_IN = r"""
import os, subprocess, sys, time
out = sys.argv[1]
child = r'''
import os, subprocess, sys, time
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True)
open(sys.argv[1] + ".g", "w").write(str(g.pid))
time.sleep(600)
'''
c = subprocess.Popen([sys.executable, "-c", child, out])
open(out + ".c", "w").write(str(c.pid))
time.sleep(600)
"""


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _wait_file(p: pathlib.Path) -> int:
    for _ in range(100):
        if p.exists() and p.read_text():
            return int(p.read_text())
        time.sleep(0.1)
    raise AssertionError(f"{p} never written")


def test_timeout_kills_child_and_grandchild(tmp_path):
    out = tmp_path / "pids"
    r = subprocess.run(
        [sys.executable, str(GUARD), "run", "--timeout", "3", "--", sys.executable, "-c", STAND_IN, str(out)],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 124
    assert "timed out" in r.stdout
    c = _wait_file(pathlib.Path(str(out) + ".c"))
    g = _wait_file(pathlib.Path(str(out) + ".g"))
    time.sleep(0.5)
    assert not _alive(c) and not _alive(g)


# Worker starts a detached grandchild, records its pid, then exits. The bench
# keeps sleeping, so at timeout the grandchild is no longer a descendant.
WORKER_EXITS_FIRST = r"""
import subprocess, sys, time
out = sys.argv[1]
worker = r'''
import subprocess, sys
g = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    start_new_session=True,
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
open(sys.argv[1], "w").write(str(g.pid))
'''
subprocess.run([sys.executable, "-c", worker, out], check=True)
time.sleep(600)
"""


def test_timeout_kills_detached_grandchild_after_worker_exits(tmp_path):
    out = tmp_path / "gpid"
    r = subprocess.run(
        [sys.executable, str(GUARD), "run", "--timeout", "3", "--",
         sys.executable, "-c", WORKER_EXITS_FIRST, str(out)],
        capture_output=True, text=True, timeout=20,
    )
    g = _wait_file(out)
    try:
        assert r.returncode == 124
        assert "timed out" in r.stdout
        time.sleep(0.5)
        assert not _alive(g)
    finally:
        if _alive(g):
            os.kill(g, signal.SIGKILL)


def test_timeout_leaves_no_child_spawned_by_sigterm_handler(tmp_path):
    late = tmp_path / "late"
    stand_in = r"""
import pathlib, signal, subprocess, sys, time

def spawn_on_term(*args):
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    pathlib.Path(sys.argv[1]).write_text(str(child.pid))

signal.signal(signal.SIGTERM, spawn_on_term)
pathlib.Path(sys.argv[2]).touch()
time.sleep(60)
"""
    ready = tmp_path / "ready"
    r = subprocess.run(
        [sys.executable, str(GUARD), "run", "--timeout", "1", "--",
         sys.executable, "-c", stand_in, str(late), str(ready)],
        capture_output=True, text=True, timeout=20,
    )
    # A hard kill can prevent the handler from running at all.
    pid = int(late.read_text()) if late.exists() else None
    try:
        assert ready.exists()
        assert r.returncode == 124
        assert "timed out" in r.stdout
        assert pid is None or not _alive(pid)
    finally:
        if pid is not None and _alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_passing_command_keeps_exit_code():
    for code in (0, 7):
        r = subprocess.run([sys.executable, str(GUARD), "run", "--timeout", "30", "--",
                            sys.executable, "-c", f"raise SystemExit({code})"])
        assert r.returncode == code


def _sleeper(cwd: pathlib.Path) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"],
                            cwd=cwd, start_new_session=True)


def test_sweep_ends_own_leftovers_and_spares_other_runner(tmp_path):
    mine, other = tmp_path / "ci-1" / "work", tmp_path / "ci-2" / "work"
    (mine / "repo" / "web").mkdir(parents=True)
    other.mkdir(parents=True)
    own, foreign = _sleeper(mine / "repo" / "web"), _sleeper(other)
    try:
        time.sleep(0.3)
        r = subprocess.run([sys.executable, str(GUARD), "sweep", str(mine)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0
        assert f"leftover process {own.pid} " in r.stdout
        assert str(foreign.pid) not in r.stdout
        own.wait(timeout=10)
        assert own.returncode == -signal.SIGTERM
        assert foreign.poll() is None
    finally:
        for p in (own, foreign):
            if p.poll() is None:
                os.kill(p.pid, signal.SIGKILL)
            p.wait()
