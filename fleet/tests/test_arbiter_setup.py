"""`gbfleet arbiter setup` (GRPH-3434): one command installs the whole-server arbiter.

Sabotage: drop the `_fail` return after `box.refused` and `test_a_server_too_old_*` fails; make
`setup` pass the key into `make_plan` args and `test_the_key_is_only_in_the_env_file` fails;
rename the service per call and `test_running_twice_*` fails; skip `put_arbiter_watcher` and
`test_a_machine_with_no_watcher_*` fails on `checkins`.
"""
from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest

from gbfleet import arbiter_setup, service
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


@pytest.fixture(autouse=True)
def world(monkeypatch):
    FakeClient.version = "2099.1.1"
    FakeClient.wanted = {"model": "claude:opus", "max_running": 2, "wanted": []}
    FakeClient.checkins = []
    loaded = []
    monkeypatch.setattr(service, "_load_systemd", lambda p: loaded.append(p.name) or "loaded")
    monkeypatch.setattr(service, "_status_after_load",
                        lambda name, kind: service.Status(name=name, kind=kind, running=True))
    monkeypatch.setattr(service, "linger", lambda: True)
    monkeypatch.setattr(service, "_this_gbfleet", lambda: "/usr/bin/gbfleet")
    return loaded


def run(key=KEY, harness=lambda v, m: ""):
    out = io.StringIO()
    code = arbiter_setup.setup("http://box.invalid", key, out=out, client_factory=FakeClient,
                               harness_check=harness, machine="m1")
    return code, out.getvalue()


def units():
    d = service.unit_dir(service.host().kind)
    return sorted(p.name for p in d.glob("*")) if d.is_dir() else []


def test_a_machine_with_no_watcher_installs_one_service_and_checks_in():
    code, out = run()
    assert code == 0, out
    assert len(units()) == 1
    assert FakeClient.checkins and FakeClient.checkins[0][0] == KEY
    assert FakeClient.checkins[0][1]["machine"] == "m1"
    assert "seen this machine check in" in out
    text = (service.unit_dir(service.host().kind) / units()[0]).read_text()
    assert "--all-projects" in text and "ruling-wanted" in text and "--repo" not in text


def test_the_key_is_only_in_the_env_file():
    code, out = run()
    assert code == 0
    env = service.env_path_for("arbiter")
    assert KEY in env.read_text()
    assert oct(env.stat().st_mode & 0o777) == "0o600"
    assert KEY not in out
    for p in service.unit_dir(service.host().kind).glob("*"):
        assert KEY not in p.read_text()


@pytest.mark.parametrize("wanted", [
    ObservationRefused("x", status=401), ObservationRefused("x", status=403)])
def test_a_wrong_or_revoked_key_installs_nothing(wanted):
    FakeClient.wanted = wanted
    code, out = run()
    assert code == 1 and "wrong or revoked" in out and "Nothing was installed" in out
    assert units() == []


def test_a_server_too_old_installs_nothing():
    FakeClient.version = "2020.1.1"
    code, out = run()
    assert code == 1 and "too old" in out and units() == []
    FakeClient.version = "2099.1.1"
    FakeClient.wanted = ObservationRefused("x", status=404)
    code, out = run()
    assert code == 1 and "too old" in out and units() == []


def test_a_missing_or_signed_out_harness_installs_nothing():
    code, out = run(harness=lambda v, m: "claude is installed but not signed in on this machine.")
    assert code == 1 and "not signed in" in out and units() == []
    FakeClient.wanted = {"model": "", "wanted": []}
    code, out = run()
    assert code == 1 and "no arbiter model" in out and units() == []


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


def test_env_token_login_warns_the_service_does_not_inherit(tmp_path, monkeypatch):
    for k in arbiter_setup._CLAUDE_TOKENS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("gbfleet.adapters.resolve", lambda vendor: None)
    out = io.StringIO()
    code = arbiter_setup.setup("http://box.invalid", KEY, out=out, client_factory=FakeClient,
                               machine="m1")
    text = out.getvalue()
    assert code == 0, text
    assert "does not inherit" in text
    assert "ANTHROPIC_API_KEY" in text
    assert "sk-test-not-a-real-key" not in text


def test_running_twice_leaves_one_service_with_the_newer_key():
    assert run()[0] == 0
    assert run(key=NEW_KEY)[0] == 0
    assert len(units()) == 1
    assert service.env_path_for("arbiter").read_text().strip().endswith(NEW_KEY)


def test_a_per_project_arbiter_service_is_named_and_left_alone():
    plan = service.make_plan(
        ["--repo", str(__import__("pathlib").Path(__file__).resolve().parents[2]),
         "--on", "ruling-wanted", "--project", "p1", "--server", "http://x",
         "--adapter", "claude"],
        name="arbiter-p1")
    service.install(plan, KEY)
    before = plan.unit_path.read_bytes()
    code, out = run()
    assert code == 0 and "arbiter-p1" in out and "alone" in out
    assert plan.unit_path.read_bytes() == before
    assert len(units()) == 2


def test_read_key_prefers_stdin_and_never_argv():
    assert arbiter_setup.read_key(stdin=io.StringIO(f"{KEY}\n")) == KEY
