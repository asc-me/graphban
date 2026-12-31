"""A fleet child never inherits the service's own name (GRPH-2334).

A supervisor run by `gbfleet service` carries `GBFLEET_SERVICE_NAME` and
`GBFLEET_SERVICE_EVERY`. A child that inherited them made its own pytest runs and
`gbfleet` calls believe they were that service, and one of them booted the real drain
out of launchd.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from conftest import SchedulerRefused
from gbfleet import service
from gbfleet.seat import Seat, instruction_for
from gbfleet.spawn import Launch, Reason, spawn, stop

SEAT = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="gbk_test")


def _await_file(path: Path, timeout: float = 15.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text()
        time.sleep(0.05)
    raise AssertionError(f"child never wrote {path}")  # pragma: no cover


def test_a_spawned_child_does_not_receive_the_service_name(tmp_path, monkeypatch):
    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "drain")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "300")
    monkeypatch.setenv("GBFLEET_PROBE_KEPT", "yes")
    out = tmp_path / "env.json"
    script = tmp_path / "dump_env.py"
    script.write_text(
        "import json, os, sys\n"
        "open(sys.argv[1], 'w').write(json.dumps(dict(os.environ)))\n",
        encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    launch = Launch(
        adapter="fake",
        argv=[sys.executable, str(script), str(out)],
        seat_path=worktree / ".cursor" / "mcp.json",
        config=SEAT.mcp_config(),
        instruction=instruction_for(SEAT, worktree, "gb/w-1"),
    )
    child = spawn(launch, worktree, "gb/w-1", tmp_path / "logs")
    try:
        env = json.loads(_await_file(out))
    finally:
        stop(child, Reason.SHUTDOWN)
    assert "GBFLEET_SERVICE_NAME" not in env
    assert "GBFLEET_SERVICE_EVERY" not in env
    # Only the service's own variables are dropped; the rest is inherited as before.
    assert env.get("GBFLEET_PROBE_KEPT") == "yes"


def test_a_launch_cannot_hand_the_service_name_back_through_env_unset_alone(monkeypatch):
    from gbfleet.spawn import inherited_environment

    launch = Launch(adapter="fake", argv=["x"], seat_path=Path("/tmp/x"), config={},
                    instruction="", env_unset=("SOMETHING_ELSE",))
    env = inherited_environment(launch, base={
        "GBFLEET_SERVICE_NAME": "drain", "GBFLEET_SERVICE_EVERY": "300", "PATH": "/bin"})
    assert env == {"PATH": "/bin"}


@pytest.mark.parametrize("kind", ["launchd", "systemd"])
def test_an_unstubbed_stop_restarting_is_refused_before_the_scheduler(kind, monkeypatch):
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    with pytest.raises(SchedulerRefused) as exc:
        service.stop_restarting("x")
    assert ("bootout" in str(exc.value)) or ("disable" in str(exc.value))


def test_a_read_of_the_scheduler_is_not_refused(monkeypatch):
    from conftest import _scheduler_mutation

    assert not _scheduler_mutation(["launchctl", "list"])
    assert not _scheduler_mutation(["systemctl", "--user", "is-active", "u"])
    assert _scheduler_mutation(["launchctl", "bootstrap", "gui/501", "/p"])
    assert _scheduler_mutation(["systemctl", "--user", "enable", "--now", "u"])


@pytest.mark.parametrize("cmd", [
    ["schtasks", "/Create", "/TN", "gbfleet-x", "/XML", "x.xml", "/F"],
    ["schtasks", "/Run", "/TN", "gbfleet-x"],
    ["schtasks", "/Change", "/TN", "gbfleet-x", "/DISABLE"],
    ["schtasks", "/End", "/TN", "gbfleet-x"],
    ["schtasks", "/Delete", "/TN", "gbfleet-x", "/F"],
    ["SCHTASKS.EXE", "/create"],
    [r"C:\Windows\System32\schtasks.exe", "/DELETE"],
])
def test_an_unstubbed_schtasks_mutation_is_refused(cmd):
    with pytest.raises(SchedulerRefused):
        service._run(cmd)


def test_a_schtasks_query_is_not_refused():
    from conftest import _scheduler_mutation

    assert not _scheduler_mutation(["schtasks", "/Query", "/TN", "gbfleet-x", "/V"])
    # Through the guard itself: the task does not exist (or there is no schtasks here), so
    # this is an exit code and never a refusal.
    code, _out = service._run(["schtasks", "/Query", "/TN", "gbfleet-no-such-task-3533"])
    assert code != 0
