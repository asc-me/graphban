"""GRPH-2552: `until --dry-run` says when its read-only plan does not return."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

KEY = "gb_test_key"

_PLAN = {
    "would_delegate": ["GRPH-X"],
    "clusters_held": 0,
    "clusters_free": 1,
    "dependency_holds": [],
    "capped_by_max_workers": False,
}


def _argv(repo: Path, server: str = "http://gb.invalid", *extra: str) -> list[str]:
    return ["until", "--repo", str(repo), "--server", server, "--adapter", "gbagent",
            "--dry-run", *extra]


@pytest.fixture
def quiet_cli(monkeypatch):
    from gbfleet import cli
    from gbfleet import until as until_mod

    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *_a, **_k: object())
    monkeypatch.setattr(until_mod, "observations_role_warning", lambda _sup: "")

    def no_lock(*_a, **_k):
        raise AssertionError("a dry run took the lock")

    monkeypatch.setattr(cli, "hold", no_lock)
    monkeypatch.setattr(cli, "run_until", no_lock)
    return cli, until_mod


def test_a_plan_past_the_deadline_exits_non_zero_and_says_so(quiet_cli, monkeypatch,
                                                             git_repo: Path, capsys):
    """Sabotage: join without a timeout (the old inline call) and this test hangs; return 0
    on the timeout and the exit-code assert fails."""
    cli, until_mod = quiet_cli
    release = threading.Event()
    plan_started = threading.Event()
    plan_finished = threading.Event()
    calls: list[str] = []

    def stuck_plan(*_a, **_k):
        calls.append("plan")
        plan_started.set()
        release.wait(30)
        plan_finished.set()
        return dict(_PLAN)

    monkeypatch.setattr(until_mod, "plan", stuck_plan)
    monkeypatch.setattr(cli, "DRY_RUN_DEADLINE_S", 0.3)
    # GRPH-2774: the 0.3s budget times the plan, not the setup before it. On a loaded
    # Windows runner the git remote/base-ref reads spent the whole budget before plan()
    # ran, so `calls` stayed empty. Stub those reads, and start the join's clock only
    # once plan() has actually started, so no runner load can fail this test before the
    # behaviour it names (a started plan missing the deadline) is exercised.
    monkeypatch.setattr(cli, "remote_for", lambda _repo: "origin")
    monkeypatch.setattr(cli, "default_ref", lambda _repo, _remote: "origin/main")
    real_join = threading.Thread.join

    def join_after_plan_start(self, timeout=None):
        if self.name == "gbfleet-dry-run-plan":
            assert plan_started.wait(30), "the dry-run reader never reached plan()"
        return real_join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", join_after_plan_start)
    try:
        code = cli.main(_argv(git_repo))
        abandoned_while_stuck = not plan_finished.is_set()
    finally:
        release.set()
    assert abandoned_while_stuck, "the deadline waited for the plan instead of abandoning it"
    assert code != 0
    assert calls == ["plan"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "the plan did not return within 0.3s" in captured.err
    assert "nothing was locked, minted or spawned" in captured.err


def test_a_scoped_plan_inside_the_deadline_is_unchanged(quiet_cli, monkeypatch,
                                                        git_repo: Path, capsys):
    cli, until_mod = quiet_cli
    seen: dict = {}

    def fast_plan(_planner, prd, *_a, **_k):
        seen["prd"] = prd
        return dict(_PLAN)

    monkeypatch.setattr(until_mod, "plan", fast_plan)
    code = cli.main(_argv(git_repo, "http://gb.invalid", "--prd", "GRPH-P129"))
    assert code == 0
    assert seen == {"prd": "GRPH-P129"}
    captured = capsys.readouterr()
    assert json.loads(captured.out) == _PLAN
    assert "would delegate 1: GRPH-X" in captured.err
    assert "did not return" not in captured.err


def test_an_error_inside_the_plan_still_reports_as_before(quiet_cli, monkeypatch,
                                                         git_repo: Path, capsys):
    """The thread hands its exception back: a ConfigError is still exit 2 with its message."""
    cli, until_mod = quiet_cli

    def bad_plan(*_a, **_k):
        raise until_mod.ConfigError("no such line")

    monkeypatch.setattr(until_mod, "plan", bad_plan)
    assert cli.main(_argv(git_repo)) == 2
    assert "gbfleet until --dry-run: no such line" in capsys.readouterr().err


def test_a_ledger_that_never_answers_does_not_leave_the_process_running(git_repo: Path):
    """The real shape: a server that accepts the connection and never replies. The process
    exits non-zero soon after the deadline; the reader thread blocked on the socket does not
    hold it open. Sabotage: make the reader thread non-daemon and the process outlives the
    deadline by the client's request timeout, so `communicate(timeout=...)` raises."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    held: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                continue
            held.append(conn)

    acceptor = threading.Thread(target=accept, daemon=True)
    acceptor.start()
    server = f"http://127.0.0.1:{listener.getsockname()[1]}"
    script = textwrap.dedent(f"""
        import sys
        from gbfleet import cli
        cli.make_adapter_factory = lambda *_a, **_k: object()
        cli.DRY_RUN_DEADLINE_S = 1.0
        sys.exit(cli.main({_argv(git_repo, server)!r}))
    """)
    env = {**__import__("os").environ, "GBFLEET_API_KEY": KEY}
    proc = subprocess.Popen([sys.executable, "-c", script], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        stop.set()
        acceptor.join(2)
        for conn in held:
            conn.close()
        listener.close()
    assert held, "the dry run never reached the ledger"
    assert proc.returncode == 1, err
    assert "the plan did not return within 1s" in err
