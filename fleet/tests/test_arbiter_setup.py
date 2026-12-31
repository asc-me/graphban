"""`gbfleet arbiter setup` (GRPH-3434): one command installs the whole-server arbiter.

Sabotage: drop the `_fail` return after `box.refused` and `test_a_server_too_old_*` fails; make
`setup` pass the key into `make_plan` args and `test_the_key_is_only_in_the_env_file` fails;
rename the service per call and `test_running_twice_*` fails; skip `put_arbiter_watcher` and
`test_a_machine_with_no_watcher_*` fails on `checkins`.

Every install test runs once per supervisor (`systemd`, `launchd`, `schtasks`) on every
platform: `world` pins `service.host`, stands in for all three loaders, and refuses any command
that would reach a real one. A test that asked the host instead passed on Linux and failed on
Windows, where the unit is UTF-16 task XML and the `until` line lives in the runner beside it.
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gbfleet import arbiter_setup, service
from gbfleet.cli import main
from gbfleet.client import ObservationRefused

KEY = "gbk_watcher_SECRET_0123456789abcdef"
NEW_KEY = "gbk_watcher_NEWER_0123456789abcdef"


class FakeClient:
    version = "2099.1.1"
    wanted: object = {"model": "claude:opus", "max_running": 2, "wanted": []}
    checkins: list = []

    def __init__(self, base_url, api_key, allowed=None, **_):
        self.api_key = api_key

    def server_info(self):
        return {"name": "graphban", "version": self.version}

    def get_arbiter_wanted(self):
        if isinstance(self.wanted, ObservationRefused):
            raise self.wanted
        return self.wanted

    def put_arbiter_watcher(self, **kw):
        FakeClient.checkins.append((self.api_key, kw))
        return kw

    def close(self):
        pass


KINDS = ["systemd", "launchd", "schtasks"]
#: Runs a test once per supervisor, whatever the machine running the suite has.
every_host = pytest.mark.parametrize("kind", KINDS)
_SUPERVISORS = {"schtasks", "launchctl", "systemctl", "loginctl"}


@pytest.fixture
def kind() -> str:
    """The supervisor `service.host()` reports. `every_host` overrides it per test."""
    return "systemd"


@pytest.fixture(autouse=True)
def world(monkeypatch, kind):
    FakeClient.version = "2099.1.1"
    FakeClient.wanted = {"model": "claude:opus", "max_running": 2, "wanted": []}
    FakeClient.checkins = []
    loaded = []
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    monkeypatch.setattr(service, "_load_systemd", lambda p: loaded.append(p.name) or "loaded")
    monkeypatch.setattr(service, "_load_schtasks", lambda p: loaded.append(p.name) or "loaded")
    monkeypatch.setattr(service, "_load_launchd",
                        lambda p: (loaded.append(p.name) or True, "loaded"))
    monkeypatch.setattr(service, "_status_after_load",
                        lambda name, kind: service.Status(name=name, kind=kind, running=True))
    monkeypatch.setattr(service, "linger", lambda: True)
    monkeypatch.setattr(service, "_this_gbfleet", lambda: "/usr/bin/gbfleet")
    real_run = service._run

    def no_real_supervisor(cmd, timeout: float = 20.0):
        tool = os.path.basename(str(cmd[0])).lower() if cmd else ""
        if tool.removesuffix(".exe") in _SUPERVISORS:
            raise AssertionError("arbiter setup test reached a real supervisor: "
                                 + " ".join(str(c) for c in cmd))
        return real_run(cmd, timeout)

    monkeypatch.setattr(service, "_run", no_real_supervisor)
    real_subprocess_run = subprocess.run

    def no_real_keychain(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd and os.path.basename(str(cmd[0])) == "security":
            raise AssertionError("arbiter setup test reached the real Keychain")
        return real_subprocess_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", no_real_keychain)
    return loaded


def run(key=KEY, harness=lambda v, m: ""):
    out = io.StringIO()
    code = arbiter_setup.setup("http://box.invalid", key, out=out, client_factory=FakeClient,
                               harness_check=harness, machine="m1")
    return code, out.getvalue()


def units():
    d = service.unit_dir(service.host().kind)
    return sorted(p.name for p in d.glob("*")) if d.is_dir() else []


def text_of(path: Path) -> str:
    """A written file as text. Task Scheduler XML is UTF-16 with a BOM; the rest is UTF-8."""
    raw = path.read_bytes()
    return raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8", "replace")


def written_files() -> list[Path]:
    """Every file setup left on the machine: units, the runner, the env file, state, logs."""
    home = service.CONFIG_DIR.parent
    return sorted(p for p in home.rglob("*") if p.is_file())


@every_host
def test_a_machine_with_no_watcher_installs_one_service_and_checks_in(kind, world):
    code, out = run()
    assert code == 0, out
    assert units() == [service.unit_path_for(arbiter_setup.NAME, kind).name]
    assert world == [arbiter_setup.NAME], "the unit was written but never handed to the supervisor"
    assert FakeClient.checkins and FakeClient.checkins[0][0] == KEY
    assert FakeClient.checkins[0][1]["machine"] == "m1"
    assert "seen this machine check in" in out
    # Read back from what is on disk, the way `status` and `teardown` do: under Task Scheduler
    # the `until` line is in the runner, not in the task XML.
    args = service.until_args_of(arbiter_setup.NAME, kind)
    assert args is not None, f"no `until` line could be read back from the {kind} unit"
    assert "--all-projects" in args and "--repo" not in args
    assert service.value_of(args, "--on") == "ruling-wanted"
    assert service.value_of(args, "--server") == "http://box.invalid"


@every_host
def test_the_key_is_only_in_the_env_file(kind):
    code, out = run()
    assert code == 0
    env = service.env_path_for(arbiter_setup.NAME)
    assert env.read_text(encoding="utf-8") == f"{service.API_KEY_ENV}={KEY}\n"
    if os.name != "nt":
        # NTFS has no mode bits to read back; `write_env` restricts the file by ACL there.
        assert oct(env.stat().st_mode & 0o777) == "0o600"
    assert KEY not in out
    unit = service.unit_path_for(arbiter_setup.NAME, kind)
    others = [p for p in written_files() if p != env]
    assert unit in others, "the walk below has to cover the service file"
    if kind == "schtasks":
        assert service.runner_path_for(arbiter_setup.NAME) in others
    for p in others:
        assert KEY not in text_of(p), f"the key is in {p}"


def test_the_key_cannot_be_given_as_an_argument(monkeypatch):
    """`gbfleet arbiter setup` takes the key from standard input, and has no flag for it."""
    seen = []
    monkeypatch.setattr(arbiter_setup, "setup", lambda server, key: seen.append((server, key)) or 0)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{KEY}\n"))
    assert main(["arbiter", "setup", "--server", "http://box.invalid"]) == 0
    assert seen == [("http://box.invalid", KEY)]
    for flag in ("--key", "--api-key"):
        with pytest.raises(SystemExit):
            main(["arbiter", "setup", "--server", "http://box.invalid", flag, KEY])
    assert seen == [("http://box.invalid", KEY)]


@pytest.mark.parametrize("wanted", [
    ObservationRefused("x", status=401), ObservationRefused("x", status=403)])
def test_a_wrong_or_revoked_key_installs_nothing(wanted):
    FakeClient.wanted = wanted
    code, out = run()
    assert code == 1 and "wrong or revoked" in out and "Nothing was installed" in out
    assert units() == [] and written_files() == []


def test_a_server_too_old_installs_nothing():
    FakeClient.version = "2020.1.1"
    code, out = run()
    assert code == 1 and "too old" in out and units() == [] and written_files() == []
    FakeClient.version = "2099.1.1"
    FakeClient.wanted = ObservationRefused("x", status=404)
    code, out = run()
    assert code == 1 and "too old" in out and units() == [] and written_files() == []


def test_a_missing_or_signed_out_harness_installs_nothing():
    code, out = run(harness=lambda v, m: "claude is installed but not signed in on this machine.")
    assert code == 1 and "not signed in" in out and units() == [] and written_files() == []
    FakeClient.wanted = {"model": "", "wanted": []}
    code, out = run()
    assert code == 1 and "no arbiter model" in out and units() == [] and written_files() == []


def test_signed_in_reads_the_login(tmp_path, monkeypatch):
    for k in arbiter_setup._CLAUDE_TOKENS:
        monkeypatch.delenv(k, raising=False)
    assert arbiter_setup.signed_in("claude", tmp_path) is False
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / ".credentials.json").write_text("{}")
    assert arbiter_setup.signed_in("claude", tmp_path) is True
    assert arbiter_setup.signed_in("grok", tmp_path) is None


def test_signed_in_on_darwin_asks_the_keychain(tmp_path, monkeypatch):
    """A signed-in Mac has no .credentials.json; the Keychain item is the login."""
    for k in arbiter_setup._CLAUDE_TOKENS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    calls = []

    def present(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(arbiter_setup.subprocess, "run", present)
    assert arbiter_setup.signed_in("claude") is True
    assert calls and calls[0][0] == [
        "security", "find-generic-password", "-s", "Claude Code-credentials"]
    assert "-w" not in calls[0][0]
    assert calls[0][1].get("stdout") is subprocess.DEVNULL
    assert calls[0][1].get("stderr") is subprocess.DEVNULL

    def missing(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 44)

    monkeypatch.setattr(arbiter_setup.subprocess, "run", missing)
    assert arbiter_setup.signed_in("claude") is False

    def cannot_ask(cmd, **kw):
        raise OSError("security missing")

    monkeypatch.setattr(arbiter_setup.subprocess, "run", cannot_ask)
    assert arbiter_setup.signed_in("claude") is None


def test_signed_in_on_linux_does_not_ask_the_keychain(tmp_path, monkeypatch):
    for k in arbiter_setup._CLAUDE_TOKENS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    def boom(cmd, **kw):
        raise AssertionError(f"linux must not call {cmd}")

    monkeypatch.setattr(arbiter_setup.subprocess, "run", boom)
    assert arbiter_setup.signed_in("claude") is False


def _setup_with_env_token(tmp_path, monkeypatch, keychain_item: bool) -> str:
    """Run setup on a Mac whose shell holds a Claude token, with the Keychain answer stubbed."""
    for k in arbiter_setup._CLAUDE_TOKENS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(arbiter_setup, "_claude_keychain_item_present", lambda: keychain_item)
    monkeypatch.setattr("gbfleet.adapters.resolve", lambda vendor: None)
    out = io.StringIO()
    code = arbiter_setup.setup("http://box.invalid", KEY, out=out, client_factory=FakeClient,
                               machine="m1")
    text = out.getvalue()
    assert code == 0, text
    assert "sk-test-not-a-real-key" not in text
    return text


def test_env_token_login_warns_the_service_does_not_inherit(tmp_path, monkeypatch):
    text = _setup_with_env_token(tmp_path, monkeypatch, keychain_item=False)
    assert "does not inherit" in text
    assert "ANTHROPIC_API_KEY" in text


def test_env_token_with_a_keychain_login_does_not_warn(tmp_path, monkeypatch):
    text = _setup_with_env_token(tmp_path, monkeypatch, keychain_item=True)
    assert "does not inherit" not in text


@every_host
def test_running_twice_leaves_one_service_with_the_newer_key(kind):
    assert run()[0] == 0
    assert run(key=NEW_KEY)[0] == 0
    assert units() == [service.unit_path_for(arbiter_setup.NAME, kind).name]
    assert service.installed_names(kind) == [arbiter_setup.NAME]
    env = service.env_path_for(arbiter_setup.NAME)
    assert env.read_text(encoding="utf-8") == f"{service.API_KEY_ENV}={NEW_KEY}\n"
    for p in written_files():
        assert KEY not in text_of(p), f"the replaced key is still in {p}"


@every_host
def test_a_per_project_arbiter_service_is_named_and_left_alone(kind, git_repo):
    plan = service.make_plan(
        ["--repo", str(git_repo), "--on", "ruling-wanted", "--project", "p1",
         "--server", "http://x", "--adapter", "claude"],
        name="arbiter-p1")
    service.install(plan, KEY, report=lambda line: None)
    kept = [plan.unit_path, plan.env_path]
    if kind == "schtasks":
        kept.append(service.runner_path_for("arbiter-p1"))
    before = [p.read_bytes() for p in kept]
    code, out = run(key=NEW_KEY)
    assert code == 0 and "arbiter-p1" in out and "alone" in out
    assert [p.read_bytes() for p in kept] == before
    assert service.installed_names(kind) == ["arbiter", "arbiter-p1"]
    assert len(units()) == 2


def test_read_key_prefers_stdin_and_never_argv():
    assert arbiter_setup.read_key(stdin=io.StringIO(f"{KEY}\n")) == KEY
