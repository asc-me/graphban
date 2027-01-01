"""GRPH-2038 — `gban fleet` adds `--server`/`--project` only to commands that take them.

A real (fake) gbfleet binary records the argv it was run with, so what is asserted is what a
supervisor would actually receive.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from gban import config
from gban.cli import _absolute_service_repo, main

URL = "http://box.example:8080"
PROJECT = "agentledger"


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    record = tmp_path / "argv.json"
    binary = tmp_path / "gbfleet"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "home"))
    monkeypatch.setenv(config.URL_ENV, URL)
    monkeypatch.setenv(config.PROJECT_ENV, PROJECT)
    monkeypatch.setenv("GBAN_ADAPTER", "claude")
    monkeypatch.delenv("GBFLEET_API_KEY", raising=False)
    monkeypatch.setattr("gban.cli.doctor_mod.find_supervisor", lambda: str(binary))
    monkeypatch.setattr("gban.cli.doctor_mod.resolve_supervisor_key", lambda project: "k")
    real_run = subprocess.run

    def run_via_interpreter(argv, **kw):
        # Windows cannot exec a shebang script, so the fake is run by the interpreter
        # everywhere; the argv after the binary is still exactly what gban built.
        if argv[0] != str(binary):  # a helper's own probe (git), not the supervisor
            return real_run(argv, **kw)
        return real_run([sys.executable, *argv], **kw)
    monkeypatch.setattr("gban.cli.subprocess.run", run_via_interpreter)

    def run(*words: str) -> list[str]:
        assert main(["fleet", *words]) == 0
        return json.loads(record.read_text())
    return run


@pytest.mark.parametrize("words", [
    ("service", "status", "--name", "X"),
    ("service", "uninstall", "--name", "X"),
    ("ps",),
    ("drain", "remove", "X"),
])
def test_a_command_without_the_flags_gets_exactly_its_own_arguments(fake, words):
    assert fake(*words) == list(words)


def test_until_still_gets_both(fake):
    argv = fake("until", "--prd", "P1")
    assert argv[0] == "until"
    assert argv[argv.index("--server") + 1] == URL
    assert argv[argv.index("--project") + 1] == PROJECT


def test_service_install_resolves_a_relative_repo_before_forwarding(fake, tmp_path, monkeypatch):
    """GRPH-3720. The settings page shows `--repo .`. `gbfleet service install` refuses
    that before `install_args` runs, so the checkout is resolved here and the absolute
    path is what the supervisor receives. `--dry-run` sits before `--`, as a person
    inserts it to read the plan without installing.

    Sabotage: skip `_absolute_service_repo` in `cmd_fleet` and the forwarded repo is `.`.
    """
    monkeypatch.chdir(tmp_path)
    argv = fake(
        "service", "install", "--dry-run", "--name", "target-moved", "--",
        "--repo", ".", "--server", URL, "--project", PROJECT, "--on", "target-moved",
    )
    cut = argv.index("--")
    assert argv[:cut] == ["service", "install", "--dry-run", "--name", "target-moved"]
    after = argv[cut + 1:]
    repo = after[after.index("--repo") + 1]
    assert repo == str(tmp_path.resolve())
    assert repo != "."


def test_a_path_the_service_calls_relative_is_resolved(monkeypatch, tmp_path):
    """GRPH-3720. The service refuses `not Path(repo).is_absolute()`. On Windows
    that is `/r`: pathlib says it has no drive, and `resolve()` is `D:\\r`, which
    the service accepts. `os.path.isabs('/r')` is true on 3.12, so deciding with
    it forwards a path the service then refuses.

    Sabotage: decide with `os.path.isabs` and `/r` is forwarded unchanged.
    """
    monkeypatch.chdir(tmp_path)
    real_is_absolute = Path.is_absolute
    real_resolve = Path.resolve
    real_isabs = os.path.isabs

    def windows_is_absolute(self):
        # pathlib on Windows: a leading slash has no drive, so it is relative.
        if os.fspath(self) == "/r":
            return False
        return real_is_absolute(self)

    def windows_resolve(self, *args, **kwargs):
        if os.fspath(self) == "/r":
            return Path("D:/r")
        return real_resolve(self, *args, **kwargs)

    def windows_312_isabs(value):
        # 3.12 called this absolute. 3.13 agrees with pathlib and returns false.
        if value == "/r":
            return True
        return real_isabs(value)

    monkeypatch.setattr(Path, "is_absolute", windows_is_absolute)
    monkeypatch.setattr(Path, "resolve", windows_resolve)
    monkeypatch.setattr(os.path, "isabs", windows_312_isabs)

    forwarded = _absolute_service_repo(
        ["gbfleet", "service", "install", "--", "--repo", "/r", "--on", "target-moved"])
    # Windows spells the resolved path with a backslash. Compare the string
    # pathlib would hand the service, not a POSIX spelling of it.
    assert forwarded[forwarded.index("--repo") + 1] == str(Path("D:/r"))


def test_service_install_leaves_an_absolute_repo_as_written(fake, tmp_path):
    repo = str(tmp_path)
    argv = fake(
        "service", "install", "--name", "target-moved", "--",
        "--repo", repo, "--server", URL, "--project", PROJECT, "--on", "target-moved",
    )
    after = argv[argv.index("--") + 1:]
    assert after[after.index("--repo") + 1] == repo


def test_service_install_puts_them_after_the_double_dash(fake):
    argv = fake("service", "install", "--name", "X", "--", "--prd", "P1")
    cut = argv.index("--")
    assert argv[:cut] == ["service", "install", "--name", "X"]
    after = argv[cut + 1:]
    assert after[after.index("--server") + 1] == URL
    assert after[after.index("--project") + 1] == PROJECT


def test_service_install_with_no_until_args_is_the_bare_reload_form(fake):
    # The reload `service status` prints: no `--`, no flags, or gbfleet reads a fresh install.
    assert fake("service", "install", "--name", "X") == ["service", "install", "--name", "X"]


def test_a_two_word_command_that_takes_them_still_gets_both(fake):
    argv = fake("drain", "create", "--prd", "P1")
    assert "--server" in argv and "--project" in argv
