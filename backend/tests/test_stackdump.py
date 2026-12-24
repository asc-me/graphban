"""GRPH-2384: a pytest process answers SIGUSR1 with its stacks and running test — only when asked.

Each test drives a REAL pytest subprocess with `tests.stackdump` loaded as a plugin, running a
test that parks in `time.sleep` or (GRPH-2391) keeps starting and ending threads, and signals
it from outside the way the CI watchdog does (scripts/stackdump_watchdog.sh). The suite's own conftest loads the same plugin; the last
tests pin that wiring and the CI steps that set the directory.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from tests import stackdump

BACKEND = Path(__file__).resolve().parents[1]
CI = BACKEND.parent / ".github" / "workflows" / "ci.yml"

pytestmark = pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="no SIGUSR1 here")

PARKED = '''
import os, time
from pathlib import Path

def test_parked_in_sleep():
    Path(os.environ["PARK_MARKER"]).write_text("ready")
    time.sleep(60)
'''

# GRPH-2391: what a TestClient request does to a dump — threads start and end while it walks
# them. An all-threads faulthandler dump from inside the signal handler segfaulted this after
# one or two signals (darwin arm64, CPython 3.12); the test must survive and pass.
CHURNING = '''
import os, threading, time
from pathlib import Path

def _recurse(n):
    return 0 if n == 0 else 1 + _recurse(n - 1)

def _churn_threads(stop):
    while not stop.is_set():
        t = threading.Thread(target=_recurse, args=(20,))
        t.start()
        t.join()

def test_busy_starting_threads():
    stop = threading.Event()
    churner = threading.Thread(target=_churn_threads, args=(stop,), name="churner")
    churner.start()
    Path(os.environ["PARK_MARKER"]).write_text("ready")
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        time.sleep(0.001)
    stop.set()
    churner.join()
'''


def _wait_for(predicate, seconds=30.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _all_threads_dumped(text: str) -> bool:
    """The Python-level handler's header AND a thread stack written after it.

    The C handler's single-thread dump says only `Stack (most recent call first):`; an
    all-threads dump names each thread (`Current thread 0x…` / `Thread 0x…`).
    """
    _, header, after = text.partition("--- all threads")
    return bool(header) and ("Current thread" in after or "Thread 0x" in after)


def _start(tmp_path: Path, dump_dir: Path | None,
           source: str = PARKED) -> tuple[subprocess.Popen, Path]:
    work = tmp_path / "work"
    work.mkdir()
    (work / "pytest.ini").write_text("[pytest]\n")
    (work / "test_parked.py").write_text(source)
    marker = tmp_path / "ready"
    env = {k: v for k, v in os.environ.items()
           if k not in (stackdump.ENV_DIR, "PYTEST_XDIST_WORKER", "PYTEST_ADDOPTS")}
    env["PARK_MARKER"] = str(marker)
    env["PYTHONPATH"] = str(BACKEND)
    if dump_dir is not None:
        env[stackdump.ENV_DIR] = str(dump_dir)
    proc = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
         "-p", "tests.stackdump", "-c", str(work / "pytest.ini"), "--rootdir", str(work),
         str(work / "test_parked.py")],
        cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if not _wait_for(marker.exists):
        proc.kill()
        out = proc.communicate()[0].decode(errors="replace")
        pytest.fail(f"the parked pytest never reached its test:\n{out}")
    return proc, work


def test_sigusr1_dumps_every_stack_and_the_running_test(tmp_path):
    dump_dir = tmp_path / "dumps"
    proc, _ = _start(tmp_path, dump_dir)
    try:
        stacks = dump_dir / f"stacks-{proc.pid}"
        current = dump_dir / f"current-{proc.pid}"
        assert stacks.exists(), "the plugin did not open stacks-<pid> at configure time"
        os.kill(proc.pid, signal.SIGUSR1)
        assert _wait_for(lambda: "test_parked_in_sleep" in stacks.read_text()), (
            f"SIGUSR1 wrote no stack naming the parked test; stacks-<pid> holds "
            f"{stacks.read_text()!r}")
        # The all-threads part comes from the Python-level handler, a moment after the C one,
        # and that handler flushes its header before it dumps (GRPH-2820): wait for a thread
        # stack AFTER the header, never for the header and then one read.
        assert _wait_for(lambda: _all_threads_dumped(stacks.read_text())), stacks.read_text()
        text = stacks.read_text()
        assert current.read_text().strip() == "test_parked.py::test_parked_in_sleep"
        # It answered without dying: a second signal dumps again.
        assert proc.poll() is None, "SIGUSR1 ended the process instead of dumping"
        before = text.count("test_parked_in_sleep")
        os.kill(proc.pid, signal.SIGUSR1)
        assert _wait_for(lambda: stacks.read_text().count("test_parked_in_sleep") > before)
    finally:
        proc.kill()
        proc.communicate()


def test_repeated_dumps_of_a_test_starting_threads_neither_kill_it_nor_fail_it(tmp_path):
    """GRPH-2391: the watchdog's dump cannot end a pytest process that would have finished."""
    dump_dir = tmp_path / "dumps"
    proc, _ = _start(tmp_path, dump_dir, CHURNING)
    sent = 0
    try:
        while proc.poll() is None and sent < 40:
            try:
                os.kill(proc.pid, signal.SIGUSR1)
            except ProcessLookupError:
                break
            sent += 1
            time.sleep(0.05)
        out = proc.communicate(timeout=60)[0].decode(errors="replace")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, (
        f"a stack dump ended the pytest process (exit {proc.returncode}) after {sent} "
        f"signals:\n{out}")
    assert "1 passed" in out, out
    assert sent >= 10, f"only {sent} dumps landed before the test finished; the test proves nothing"
    text = (dump_dir / f"stacks-{proc.pid}").read_text()
    # Every thread, the second one included, not only the one the signal interrupted.
    assert "--- all threads" in text and "_churn_threads" in text, text


def test_unset_writes_nothing_and_installs_no_handler(tmp_path):
    dump_dir = tmp_path / "dumps"
    proc, work = _start(tmp_path, None)
    try:
        # No handler: SIGUSR1 has its default action and ends the process.
        os.kill(proc.pid, signal.SIGUSR1)
        proc.wait(timeout=30)
        assert proc.returncode == -signal.SIGUSR1, (
            f"SIGUSR1 did not take its default action (exit {proc.returncode}): something "
            f"installed a handler with {stackdump.ENV_DIR} unset")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()
    assert not dump_dir.exists()
    assert not [p for p in work.rglob("*") if p.name.startswith(("stacks-", "current-"))]


def test_the_suite_conftest_loads_the_plugin(request):
    assert request.config.pluginmanager.has_plugin("tests.stackdump"), (
        "tests/conftest.py no longer loads tests.stackdump, so CI's GB_STACKDUMP_DIR "
        "would dump nothing")


def _pytest_step(job: dict) -> dict:
    steps = [s for s in job["steps"] if "pytest" in (s.get("run") or "")]
    assert len(steps) == 1, steps
    return steps[0]


@pytest.mark.parametrize("job", ["backend-sqlite", "backend-postgres"])
def test_both_backend_shard_jobs_run_pytest_under_the_watchdog(job):
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    step = _pytest_step(jobs[job])
    assert "scripts/stackdump_watchdog.sh" in step["run"], step["run"]
    assert "-- .venv/bin/python -m pytest" in step["run"], step["run"]
    assert stackdump.ENV_DIR in (step.get("env") or {}), step
    # GRPH-2757: the 15-minute bound is this step, so a hung pytest still dies here. The job
    # ceiling is 30 so checkout and setup cannot cancel the step. The dump offsets still fire
    # before the step bound. Sabotage: drop `timeout-minutes` from this step, or set the job
    # back to 15, or move an offset to 900 or above.
    assert step.get("timeout-minutes") == 15, step
    assert jobs[job]["timeout-minutes"] == 30
    offsets = step["run"].split("stackdump_watchdog.sh", 1)[1].split()[0]
    assert all(int(s) < step["timeout-minutes"] * 60 for s in offsets.split(",")), offsets


def test_the_watchdog_dumps_a_running_pytest_and_keeps_its_exit_status(tmp_path):
    """The script end to end: a 2s offset against a parked pytest prints its stack and test."""
    dump_dir = tmp_path / "dumps"
    work = tmp_path / "work"
    work.mkdir()
    (work / "pytest.ini").write_text("[pytest]\n")
    (work / "test_short.py").write_text(
        "import time\n\ndef test_short_park():\n    time.sleep(6)\n    assert False\n")
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_XDIST_WORKER", "PYTEST_ADDOPTS")}
    env[stackdump.ENV_DIR] = str(dump_dir)
    env["PYTHONPATH"] = str(BACKEND)
    out = subprocess.run(
        [str(BACKEND / "scripts" / "stackdump_watchdog.sh"), "2", "--",
         sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
         "-p", "tests.stackdump", "-c", str(work / "pytest.ini"), "--rootdir", str(work),
         str(work / "test_short.py")],
        cwd=work, env=env, capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 1, out.stdout + out.stderr     # pytest's own failure, passed through
    assert "running: test_short.py::test_short_park" in out.stdout, out.stdout
    assert "test_short_park" in out.stdout.split("running:", 1)[1], out.stdout
