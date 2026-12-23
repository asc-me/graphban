"""GRPH-2762: `gban harness test <name>` runs one short prompt and prints the reply.

The adapter is fake. The command, the timeout, and the fresh home are real.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from gban import config, doctor, harness, machine
from gban.cli import main

_TIME = re.compile(r"\d+\.\d\ds$")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV, doctor.SUPERVISOR_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


class _Reply:
    def __init__(self, text):
        self.text = text
        self.homes = []

    def run(self, prompt, home, timeout):
        self.homes.append(Path(home))
        assert "ok" in prompt
        return self.text


class _Hang:
    def __init__(self):
        self.entered = threading.Event()
        self.finished = threading.Event()

    def run(self, prompt, home, timeout):
        self.entered.set()
        time.sleep(2)
        self.finished.set()
        return "late"


def _no_gbfleet(monkeypatch):
    monkeypatch.setattr(machine, "_read_gbfleet_roster", lambda: {"ok": False, "installed": False})


def _claude_on_path(monkeypatch):
    """`gban harness test` stops when `which` cannot see a roster binary.

    These three commands are about a harness that started. The runner's PATH is
    not that fact: Windows CI has no `claude`, so the real lookup takes the
    not-installed exit before the adapter runs."""
    monkeypatch.setattr(
        harness.shutil, "which",
        lambda binary: "/bin/claude" if binary == "claude" else None,
    )


def test_a_reply_prints_available_the_reply_and_the_time(home, monkeypatch, capsys):
    """Acceptance: a fake adapter that replies. The command prints all three."""
    reply = _Reply("pong from the fake\nand a second line")
    _claude_on_path(monkeypatch)
    monkeypatch.setattr(harness, "adapter_for_test", lambda name: reply)
    code = main(["harness", "test", "claude"])
    line = capsys.readouterr().out.splitlines()[0]
    assert code == 0
    assert line.startswith("available  pong from the fake  ")
    assert _TIME.search(line)
    assert "second line" not in line
    assert reply.homes and reply.homes[0].is_dir() is False  # the fresh home is gone


def test_no_reply_prints_error_after_the_time_limit(home, monkeypatch, capsys):
    """Acceptance: a fake that never replies. The limit wins, and the line says no reply."""
    hang = _Hang()
    _claude_on_path(monkeypatch)
    monkeypatch.setattr(harness, "adapter_for_test", lambda name: hang)
    monkeypatch.setattr(harness, "TEST_TIMEOUT", 0.2)
    code = main(["harness", "test", "claude"])
    line = capsys.readouterr().out.splitlines()[0]
    assert code == 1
    assert line.startswith("error  ")
    assert "no reply in 0.2 s" in line
    assert hang.entered.is_set()
    assert not hang.finished.is_set()  # the limit won while the adapter was still running


def test_the_default_limit_is_the_bridge_give_up(home):
    assert harness.TEST_TIMEOUT == harness.PROBE_TIMEOUT == 30
    assert harness.no_reply_reason(30) == "no reply in 30 s"


def test_a_spawn_refusal_is_could_not_start_not_a_harness_failure(home, monkeypatch, capsys):
    class Refused:
        def run(self, prompt, home, timeout):
            raise OSError("spawn refused")

    _claude_on_path(monkeypatch)
    monkeypatch.setattr(harness, "adapter_for_test", lambda name: Refused())
    code = main(["harness", "test", "claude"])
    line = capsys.readouterr().out.splitlines()[0]
    assert code == 1
    assert line == "error  test could not start: spawn refused"


def test_a_missing_home_is_could_not_start(home, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr(harness.tempfile, "TemporaryDirectory", boom)
    got = harness.run_harness_test("claude", timeout=1)
    assert got["state"] == "error"
    assert got["detail"] == "test could not start: no space"


def test_an_empty_reply_is_not_available(home):
    got = harness.run_harness_test("claude", adapter=_Reply("  \n"), timeout=1)
    assert got["state"] == "error"
    assert "no text answer" in got["detail"]


def test_a_test_starts_through_the_fleet_adapter_in_a_fresh_home(home, monkeypatch):
    """Same adapter, same kind of home: launch builds the argv, cwd is the fresh directory,
    and the environment is the one the fleet would hand the child — not a wiped HOME."""
    seen = {}

    class Impl:
        binary = "claude"

        def launch(self, seat, tree, instruction, binary, model="", tuning=None, debug_file=None):
            seen["tree"] = tree.path
            seen["instruction"] = Path(instruction).read_text(encoding="utf-8")
            seen["binary"] = binary

            class Launch:
                argv = [str(binary), "--print"]
                stdin_file = Path(instruction)
                seat_path = tree.path / "seat.json"
                config = {"mcpServers": {}}
                seat_format = "json"
                env = {"FROM_ADAPTER": "1"}
                env_unset = ()

            return Launch()

    class Seat:
        def __init__(self, code, server_url, api_key):
            seen["seat"] = (code, server_url)

    class Tree:
        def __init__(self, path, branch, repo):
            self.path = path
            self.branch = branch
            self.repo = repo

    def write_seat(path, config, fmt):
        Path(path).write_text("seat", encoding="utf-8")
        seen["wrote"] = Path(path)

    def environment(launch):
        seen["launch_env"] = dict(launch.env)
        return {"HOME": "/operator", "FROM_ADAPTER": "1"}

    def load():
        return ({"claude": Impl()}, RuntimeError, Seat, write_seat, environment, Tree)

    monkeypatch.setattr(harness, "_load_fleet", load)
    monkeypatch.setattr(harness.shutil, "which", lambda binary: f"/bin/{binary}")

    def exec_(argv, stdin, cwd, timeout, env=None):
        seen["argv"] = argv
        seen["stdin"] = stdin
        seen["cwd"] = cwd
        seen["env"] = env
        return 0, "ok\n", ""

    monkeypatch.setattr(harness, "_exec", exec_)
    work = home / "run"
    work.mkdir()
    text = harness.ChildPrompt("claude").run(harness.TEST_PROMPT, work, 5)
    assert text == "ok"
    assert seen["tree"] == work
    assert seen["cwd"] == str(work)
    # Windows Path stringifies a leading slash as a backslash. The claim is that
    # launch used the binary `which` returned, not a particular slash spelling.
    assert Path(seen["argv"][0]) == Path("/bin/claude") and "--print" in seen["argv"]
    assert "ok" in seen["instruction"] and seen["stdin"] == seen["instruction"]
    assert seen["env"] == {"HOME": "/operator", "FROM_ADAPTER": "1"}
    assert seen["launch_env"] == {"FROM_ADAPTER": "1"}
    assert seen["seat"][0] == "harness-test"
    assert seen["wrote"].is_file() is False  # the seat does not outlive the test


def test_without_gbfleet_claude_uses_the_bridge_one_shot_in_that_home(home, monkeypatch):
    def missing():
        raise ImportError("no gbfleet")

    monkeypatch.setattr(harness, "_load_fleet", missing)
    monkeypatch.setattr(harness.shutil, "which", lambda binary: f"/bin/{binary}")
    seen = {}

    def exec_(argv, stdin, cwd, timeout, env=None):
        seen["argv"] = argv
        seen["cwd"] = cwd
        seen["stdin"] = stdin
        return 0, json.dumps({"result": "ok from bridge"}), ""

    monkeypatch.setattr(harness, "_exec", exec_)
    work = home / "bridge"
    work.mkdir()
    text = harness.ChildPrompt("claude").run("Reply with the single word: ok", work, 5)
    assert text == "ok from bridge"
    assert seen["cwd"] == str(work)
    assert "--print" in seen["argv"]
    assert seen["stdin"] and "ok" in seen["stdin"]


def test_without_gbfleet_another_harness_cannot_start(home, monkeypatch):
    monkeypatch.setattr(harness, "_load_fleet", lambda: (_ for _ in ()).throw(ImportError("no")))
    got = harness.run_harness_test("codex", timeout=1)
    assert got["state"] == "error"
    assert got["detail"].startswith("test could not start:")
    assert "gbfleet is not installed" in got["detail"]


def test_different_harnesses_run_side_by_side(home, monkeypatch):
    barrier = threading.Barrier(2)
    seen = []

    class Side:
        def __init__(self, name):
            self.name = name

        def run(self, prompt, home, timeout):
            seen.append(("start", self.name))
            barrier.wait(timeout=2)
            seen.append(("end", self.name))
            return f"reply-{self.name}"

    monkeypatch.setattr(harness, "adapter_for_test", lambda name: Side(name))
    results = {}

    def go(name):
        results[name] = harness.run_harness_test(name, timeout=3)

    threads = [threading.Thread(target=go, args=(name,)) for name in ("claude", "grok")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(4)
    assert set(results) == {"claude", "grok"}
    assert results["claude"]["reply"] == "reply-claude"
    assert results["grok"]["reply"] == "reply-grok"
    # Both had entered run before either left it: a queue would break the barrier.
    starts = [name for event, name in seen if event == "start"]
    assert starts == ["claude", "grok"] or starts == ["grok", "claude"]
    assert seen.index(("end", starts[0])) > seen.index(("start", starts[1]))


def test_a_second_test_of_the_same_harness_joins_the_running_one(home, monkeypatch):
    """The second call joins the probe already in flight.

    The probe blocks on `release`, which the test sets only after the joiner
    has read the holder's token. A short `Event.wait` used to be the order:
    under `pytest -n auto` that wait expired, the first probe ended, and the
    second started its own. A timeout here only fails the test.
    """
    calls = []
    started = threading.Event()
    release = threading.Event()
    have_token = threading.Event()

    class Once:
        def run(self, prompt, home, timeout):
            calls.append(Path(home))
            started.set()
            release.wait()
            return "only-once"

    monkeypatch.setattr(harness, "adapter_for_test", lambda name: Once())
    real_token = harness._lock_token

    def watch_token(lock):
        got = real_token(lock)
        if got:
            have_token.set()
        return got

    monkeypatch.setattr(harness, "_lock_token", watch_token)
    results = []

    def go():
        results.append(harness.run_harness_test("claude", timeout=60))

    first = threading.Thread(target=go)
    second = threading.Thread(target=go)
    try:
        first.start()
        assert started.wait(60)
        second.start()
        assert have_token.wait(60)
        assert len(calls) == 1
        release.set()
        first.join(60)
        second.join(60)
    finally:
        release.set()
    assert not first.is_alive() and not second.is_alive()
    assert len(calls) == 1
    assert [row["state"] for row in results] == ["available", "available"]
    assert {row["reply"] for row in results} == {"only-once"}


def test_the_lock_appears_with_its_pid_already_inside(home, monkeypatch):
    """The lock path is never mkdir'd. It is renamed into place with pid and token.

    That is the window a second caller used: the directory existed, the pid
    file did not, `_lock_holder_dead` said the holder was gone, and it ran
    its own probe.
    """
    root = config.home() / harness._TEST_DIR
    root.mkdir(parents=True)
    lock = root / "claude.lock"
    made = []
    real_mkdir = Path.mkdir

    def spy(self, mode=0o777, parents=False, exist_ok=False):
        made.append(self.name)
        return real_mkdir(self, mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", spy)
    assert harness._try_lock(lock, "tok-1") is True
    assert "claude.lock" not in made
    assert (lock / "pid").read_text(encoding="utf-8").strip() == str(os.getpid())
    assert (lock / "token").read_text(encoding="utf-8").strip() == "tok-1"
    assert harness._try_lock(lock, "tok-2") is False
    assert (lock / "token").read_text(encoding="utf-8").strip() == "tok-1"


def test_a_lock_whose_holder_is_gone_can_be_taken(home):
    root = config.home() / harness._TEST_DIR
    root.mkdir(parents=True)
    lock = root / "claude.lock"
    lock.mkdir()
    (lock / "pid").write_text("0", encoding="utf-8")
    assert harness._try_lock(lock, "tok-new") is True
    assert (lock / "pid").read_text(encoding="utf-8").strip() == str(os.getpid())
    assert (lock / "token").read_text(encoding="utf-8").strip() == "tok-new"


def test_a_fresh_pidless_lock_is_not_taken(home):
    """No pid file, and the directory is new: that is the teardown window.

    Stealing it now races a holder that unlinked the pid and has not removed
    the token. The missing pid is not dead on its own, so the joiner waits.
    """
    root = config.home() / harness._TEST_DIR
    root.mkdir(parents=True)
    lock = root / "claude.lock"
    lock.mkdir()
    (lock / "token").write_text("old", encoding="utf-8")
    assert harness._pid_text_dead(None) is False
    assert harness._lock_holder_dead(lock) is False
    assert harness._try_lock(lock, "tok-new") is False
    assert not (lock / "pid").exists()
    assert (lock / "token").read_text(encoding="utf-8") == "old"


def test_a_pidless_lock_older_than_the_grace_is_taken(home):
    """A pidless directory older than the grace is a leftover, and it is taken.

    A holder interrupted mid-rmtree, or a lock the old mkdir-first code left
    behind, used to stay forever: the steal refused a missing pid, the joiner
    saw that missing pid as a dead holder and returned nothing, and every later
    test of that harness reported that it could not take the lock.
    """
    root = config.home() / harness._TEST_DIR
    root.mkdir(parents=True)
    lock = root / "claude.lock"
    lock.mkdir()
    (lock / "token").write_text("old", encoding="utf-8")
    stale = time.time() - harness._PIDLESS_GRACE_S - 5
    os.utime(lock, (stale, stale))
    assert harness._lock_holder_dead(lock) is True
    assert harness._try_lock(lock, "tok-new") is True
    assert (lock / "pid").read_text(encoding="utf-8").strip() == str(os.getpid())
    assert (lock / "token").read_text(encoding="utf-8").strip() == "tok-new"


def test_a_stale_pidless_lock_does_not_block_the_next_harness_test(home, monkeypatch):
    """The leftover is the state run_harness_test used to refuse forever."""
    calls = []

    class Once:
        def run(self, prompt, home, timeout):
            calls.append(prompt)
            return "after-leftover"

    monkeypatch.setattr(harness, "adapter_for_test", lambda name: Once())
    root = config.home() / harness._TEST_DIR
    root.mkdir(parents=True)
    lock = root / "claude.lock"
    lock.mkdir()
    (lock / "token").write_text("old", encoding="utf-8")
    stale = time.time() - harness._PIDLESS_GRACE_S - 5
    os.utime(lock, (stale, stale))
    got = harness.run_harness_test("claude", timeout=3)
    assert got["state"] == "available"
    assert got["reply"] == "after-leftover"
    assert len(calls) == 1


def test_the_next_report_carries_a_test_the_probe_never_ran(home, monkeypatch):
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr(machine, "_version", lambda dist: "")
    monkeypatch.setattr(machine.shutil, "which", lambda binary: "/bin/codex" if binary == "codex" else None)
    monkeypatch.setattr(machine, "_binary_version", lambda exe: "1")
    monkeypatch.setattr(machine, "probe", lambda name: pytest.fail(f"probed {name}"))
    machine.remember_test("codex", {"state": "available", "reply": "pong", "detail": "pong"},
                          now=1_700_000_000)
    got = {row["name"]: row for row in machine._harnesses()}
    assert got["codex"]["state"] == "available"
    assert got["codex"]["detail"] == "pong"
    assert got["codex"]["tested_at"].startswith("2023-11-14T22:13:20")
    assert got["claude"]["state"] == "not_installed"
    assert "tested_at" not in got["claude"]


def test_a_missing_binary_is_not_installed_even_with_an_old_reply(home, monkeypatch):
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr(machine.shutil, "which", lambda binary: None)
    monkeypatch.setattr(machine, "_binary_version", lambda exe: "")
    machine.remember_test("claude", {"state": "available", "reply": "pong", "detail": "pong"},
                          now=1_700_000_000)
    got = {row["name"]: row for row in machine._harnesses()}
    assert got["claude"]["state"] == "not_installed"
    assert "tested_at" not in got["claude"]


def test_a_newer_probe_is_kept_over_an_older_test(home, monkeypatch):
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr(machine.shutil, "which", lambda binary: "/bin/claude" if binary == "claude" else None)
    monkeypatch.setattr(machine, "_binary_version", lambda exe: "1")
    monkeypatch.setattr(machine, "probe", lambda name: {
        "state": "available", "detail": "", "tested_at": "2099-01-01T00:00:00+00:00"})
    machine.remember_test("claude", {"state": "error", "reply": "", "detail": "old failure"},
                          now=1_700_000_000)
    got = {row["name"]: row for row in machine._harnesses()}["claude"]
    assert got["state"] == "available"
    assert got["detail"] == ""
    assert got["tested_at"] == "2099-01-01T00:00:00+00:00"


def test_a_reachable_box_is_sent_the_test_and_not_probed_again(home, monkeypatch, capsys):
    """The call, not only the flag: `publish_test` passes probe_offered=False, and `send`
    has to forward it. A probe here is a second one-shot whose newer time replaces the reply."""
    config.save_settings(url="http://box.example", project="core")
    posted = {}

    class Client:
        def call(self, method, path, body):
            posted["method"] = method
            posted["path"] = path
            posted["body"] = body

    probed = []

    def _probe(name):
        probed.append(name)
        # Newer than the test just stored. If send probes, this replaces the reply.
        return {"state": "error", "detail": "second one-shot",
                "tested_at": "2099-01-01T00:00:00+00:00"}

    monkeypatch.setattr(machine, "authenticated", lambda url, act="": Client())
    monkeypatch.setattr(machine, "probe", _probe)
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr(machine, "_version", lambda dist: "")
    monkeypatch.setattr(machine.shutil, "which",
                        lambda binary: "/bin/claude" if binary == "claude" else None)
    monkeypatch.setattr(machine, "_binary_version", lambda exe: "1")
    monkeypatch.setattr(harness, "adapter_for_test", lambda name: _Reply("pong"))
    code = main(["harness", "test", "claude"])
    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0].startswith("available  pong  ")
    assert "UNKNOWN" not in out
    assert probed == []
    assert posted["method"] == "POST" and posted["path"] == "/api/machines/report"
    assert posted["body"]["harness_only"] is True
    assert posted["body"]["lines"] == []
    row = {h["name"]: h for h in posted["body"]["harnesses"]}["claude"]
    assert row["state"] == "available"
    assert row["detail"] == "pong"
    assert row["tested_at"]


def test_an_older_server_is_not_sent_an_empty_doctor_report(home, monkeypatch, capsys):
    """Dropping `harness_only` and retrying would post `lines=[]` and wipe a clean doctor.
    One refusal that names the field is UNKNOWN, and the body still carried the flag."""
    config.save_settings(url="http://box.example", project="core")
    posted = []

    class Client:
        def call(self, method, path, body):
            posted.append({"method": method, "path": path, "body": body})
            raise machine.Refused(422, "body.harness_only: Extra inputs are not permitted")

    monkeypatch.setattr(machine, "authenticated", lambda url, act="": Client())
    monkeypatch.setattr(machine, "probe", lambda name: pytest.fail(f"probed {name}"))
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr(machine.shutil, "which",
                        lambda binary: "/bin/claude" if binary == "claude" else None)
    monkeypatch.setattr(machine, "_binary_version", lambda exe: "1")
    monkeypatch.setattr(harness, "adapter_for_test", lambda name: _Reply("pong"))
    code = main(["harness", "test", "claude"])
    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0].startswith("available  pong  ")
    assert "UNKNOWN" in out
    assert "replace the doctor report" in out
    assert len(posted) == 1
    assert posted[0]["body"]["harness_only"] is True
    assert posted[0]["body"]["lines"] == []


def test_an_unreachable_box_names_the_server_and_the_next_report_still_has_the_result(
        home, monkeypatch, capsys):
    config.save_settings(url="http://box.example", project="core")
    reply = _Reply("pong")
    monkeypatch.setattr(harness, "adapter_for_test", lambda name: reply)
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr(machine.shutil, "which", lambda binary: "/bin/claude" if binary == "claude" else None)
    monkeypatch.setattr(machine, "_binary_version", lambda exe: "1")
    monkeypatch.setattr(machine, "probe", lambda name: {"state": "not_tested", "detail": ""})
    code = main(["harness", "test", "claude"])
    out = capsys.readouterr().out
    assert code == 0
    assert "available  pong  " in out
    assert "UNKNOWN" in out
    assert "http://box.example" in out
    assert "no stored session" in out
    stored = {row["name"]: row for row in machine._harnesses()}["claude"]
    assert stored["state"] == "available" and stored["detail"] == "pong"


def test_an_uninstalled_harness_exits_nonzero_names_the_install_and_runs_nothing(
        home, monkeypatch, capsys):
    """Acceptance: a roster harness that is not on PATH. The install command is named,
    and nothing starts — no home, no lock, no process, no report."""
    _no_gbfleet(monkeypatch)

    def boom(*_args, **_kwargs):
        raise AssertionError("the test ran")

    monkeypatch.setattr(harness, "run_harness_test", boom)
    monkeypatch.setattr(machine, "publish_test", boom)
    monkeypatch.setattr(harness.shutil, "which", lambda binary: None)
    code = main(["harness", "test", "qwen-code"])
    out = capsys.readouterr().out
    assert code == 1
    assert "qwen-code is not installed" in out
    assert ("curl -fsSL https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/"
            "installation/install-qwen-standalone.sh | bash") in out
    assert not (home / "harness-tests").exists()


def test_the_bridge_test_route_runs_the_same_test(home, monkeypatch):
    """The web Test asks this route. The server, not only the function: a POST through
    the handler the bridge serves. Dropping the entry from `chat_routes` is a 404."""
    monkeypatch.setattr(
        harness, "run_harness_test",
        lambda name: harness._result("available", "pong", 0.2, "pong"))
    status, body = harness.handle_harness_test({"name": "claude"})
    assert status == 200
    assert body["name"] == "claude" and body["reply"] == "pong"
    assert str(body["tested_at"]).endswith("Z")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = "bridge-token"
    server = harness.bind(
        "127.0.0.1", port, harness.make_handler(token, harness.chat_routes()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/harnesses/claude/test",
            data=b"{}", method="POST",
            headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            served = json.loads(resp.read().decode())
    finally:
        server.shutdown()
        server.server_close()
    assert served["name"] == "claude" and served["reply"] == "pong"
