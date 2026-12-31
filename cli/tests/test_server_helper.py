"""The compose update helper unit `gban server install` writes (GRPH-2124): a systemd user unit
on Linux (the shipped `scripts/graphban-compose-host.service`, pointed at this install) and a
launchd LaunchAgent on macOS — each at the source clone, the compose directory and the 0600
socket. The service manager is faked; nothing is loaded."""
from __future__ import annotations

import plistlib
import stat
import sys
from pathlib import Path

import pytest

from gban import server as server_mod

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="gban server install is macOS/Linux")

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED = REPO_ROOT / "scripts" / "graphban-compose-host.service"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", "/opt/homebrew/bin:/usr/bin:/bin")
    root = tmp_path / "server"
    (root / "src" / "scripts").mkdir(parents=True)
    (root / "src" / "scripts" / server_mod.HELPER_UNIT).write_text(SHIPPED.read_text())
    calls: list[list[str]] = []
    monkeypatch.setattr(server_mod, "_svc_run", lambda argv, timeout=20.0: calls.append(argv) or (0, ""))
    monkeypatch.setattr(server_mod, "_socket_ready", lambda path: True)
    return root, calls


def _helper_argv(argv: list[str]) -> dict:
    i = argv.index("listen")
    assert argv[i - 1].endswith("scripts/graphban_compose_host.py")
    flags = argv[i + 1:]
    return dict(zip(flags[::2], flags[1::2]))


def test_linux_installs_the_shipped_systemd_user_unit_pointed_at_this_install(home, monkeypatch):
    home, calls = home
    monkeypatch.setattr(server_mod, "_platform", lambda: "linux")
    state = server_mod.install_helper(home)

    unit = Path.home() / ".config" / "systemd" / "user" / "graphban-compose-host.service"
    text = unit.read_text()
    assert "%h" not in text, "every ubuntu-srv path is replaced"
    exec_line = next(l for l in text.splitlines() if l.startswith("ExecStart="))
    args = _helper_argv(exec_line.split("=", 1)[1].split())
    assert args == {"--repo": str(home / "src"), "--dir": str(home / "compose"),
                    "--socket": str(home / "apply" / "apply.sock")}
    assert exec_line.split("=", 1)[1].split()[1] == str(home / "src" / "scripts" / "graphban_compose_host.py")
    assert "Environment=PATH=/opt/homebrew/bin:/usr/bin:/bin" in text, "deploy.sh finds docker/git"
    assert "WantedBy=default.target" in text, "a user unit"
    assert "KillMode=process" in text, "a helper exit must not kill a running deploy.sh"
    assert ["systemctl", "--user", "enable", "--now", server_mod.HELPER_UNIT] in calls
    assert stat.S_IMODE((home / "apply").stat().st_mode) == 0o700
    assert state.startswith("running")


def test_macos_installs_a_launchd_launch_agent_pointed_at_this_install(home, monkeypatch):
    home, calls = home
    monkeypatch.setattr(server_mod, "_platform", lambda: "darwin")
    state = server_mod.install_helper(home)

    unit = Path.home() / "Library" / "LaunchAgents" / f"{server_mod.HELPER_LABEL}.plist"
    job = plistlib.loads(unit.read_bytes())
    assert job["Label"] == server_mod.HELPER_LABEL
    argv = job["ProgramArguments"]
    assert argv[1] == str(home / "src" / "scripts" / "graphban_compose_host.py")
    assert _helper_argv(argv) == {"--repo": str(home / "src"), "--dir": str(home / "compose"),
                                  "--socket": str(home / "apply" / "apply.sock")}
    assert job["RunAtLoad"] is True
    assert job["EnvironmentVariables"]["PATH"] == "/opt/homebrew/bin:/usr/bin:/bin"
    assert not any("@" in str(v) for v in argv), "every placeholder is filled"
    assert any(c[:2] == ["launchctl", "bootstrap"] and c[-1] == str(unit) for c in calls)
    assert state.startswith("running")


def test_the_helper_itself_makes_its_socket_owner_only():
    """The unit names the socket; the helper binds it and chmods it 0600. Pin that, since the
    install's "0600 socket" rests on it."""
    text = (REPO_ROOT / "scripts" / "graphban_compose_host.py").read_text()
    assert "os.chmod(sock_path, 0o600)" in text


def test_a_socket_that_never_appears_is_not_reported_as_running(home, monkeypatch):
    home, _calls = home
    monkeypatch.setattr(server_mod, "_platform", lambda: "linux")
    monkeypatch.setattr(server_mod, "_socket_ready", lambda path: False)
    now = [0.0]
    monkeypatch.setattr(server_mod, "_clock", lambda: now[0])
    monkeypatch.setattr(server_mod, "_sleep", lambda s: now.__setitem__(0, now[0] + s))
    state = server_mod.install_helper(home)
    assert "has not appeared" in state and "cannot install until it runs" in state
