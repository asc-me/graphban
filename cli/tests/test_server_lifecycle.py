"""`gban server status / stop / start / uninstall` (GRPH-2126), on the install's own fakes.

Each test installs with every external fake from `test_server_install.World`, then drives the
lifecycle verb through the real CLI. Nothing starts a container or touches a real service.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from gban import cli as cli_mod, harness as harness_mod, output, server as server_mod
from test_server_install import World

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="gban server is macOS/Linux")


class LifeWorld(World):
    """The install world, plus `docker compose ps --format json` rows and `down` / volume rm."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.active: set[str] = set()

    def _run(self, argv, **kw):
        if argv[:2] == ["docker", "compose"] and "ps" in argv and "json" in argv:
            self.runs.append(list(argv))
            rows = [{"Name": "graphban-local-api-1", "Service": "api", "State": "running",
                     "Health": "healthy",
                     "Publishers": [{"PublishedPort": server_mod.env_ports(self.env)[1]}]},
                    {"Name": "graphban-local-web-1", "Service": "web", "State": "running",
                     "Health": "",
                     "Publishers": [{"PublishedPort": server_mod.env_ports(self.env)[0]},
                                    {"PublishedPort": server_mod.env_https_port(self.env)}]}]
            out = "\n".join(json.dumps(r) for r in rows) if self.stack else ""
            return subprocess.CompletedProcess(argv, 0, out, "")
        if argv[:2] == ["docker", "compose"] and "down" in argv:
            self.runs.append(list(argv))
            self.stack = False
            if "-v" in argv:
                self.volume = False
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["docker", "volume", "rm"]:
            self.runs.append(list(argv))
            self.volume = False
            return subprocess.CompletedProcess(argv, 0, "", "")
        return super()._run(argv, **kw)

    def _svc_run(self, argv, timeout=20.0):
        self.svc.append(list(argv))
        if "is-active" in argv:
            return (0, "") if argv[-1] in self.active else (3, "inactive")
        if argv[:3] == ["systemctl", "--user", "enable"]:
            self.active.add(argv[-1])
        if argv[:3] == ["systemctl", "--user", "disable"]:
            self.active.discard(argv[-1])
        return 0, ""

    def _install(self):
        unit, warnings = super()._install()
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Service]\n")  # the bridge unit `gban harness install` writes
        self.active.add(harness_mod.UNIT)
        return unit, warnings


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = LifeWorld(tmp_path, monkeypatch)
    monkeypatch.setattr(harness_mod, "install", w._install)
    monkeypatch.setattr(server_mod, "_healthy", lambda url: True)
    return w


def _srv(*argv, json_out=False):
    return cli_mod.main([*(["--json"] if json_out else []), "server", *argv])


def _installed(world, *extra):
    assert _srv("install", *extra) == 0
    world.runs.clear()
    world.svc.clear()


# ---- uninstall --------------------------------------------------------------------------------


def test_uninstall_keeps_data_and_env_file_and_removes_both_services(world, capsys):
    _installed(world)
    helper = server_mod.helper_unit_path("systemd")
    bridge = harness_mod.unit_path("systemd")
    assert helper.exists() and bridge.exists()
    env_before = world.env.read_bytes()
    capsys.readouterr()

    assert _srv("uninstall") == 0

    downs = [r for r in world.runs if "down" in r]
    assert downs and "-v" not in downs[0], "the default uninstall must keep the volume"
    assert not [r for r in world.runs if r[:3] == ["docker", "volume", "rm"]]
    assert world.volume
    assert world.env.read_bytes() == env_before
    assert not helper.exists() and not bridge.exists()
    assert ["systemctl", "--user", "disable", "--now", server_mod.HELPER_UNIT] in world.svc
    assert ["systemctl", "--user", "disable", "--now", harness_mod.UNIT] in world.svc
    out = capsys.readouterr().out
    assert "kept the data volume" in out and str(world.env) in out


def test_reinstall_after_uninstall_reuses_the_kept_data(world, capsys):
    _installed(world)
    secrets_before = world.env.read_bytes()
    assert _srv("uninstall") == 0
    capsys.readouterr()
    assert _srv("install") == 0
    assert server_mod.REUSING in capsys.readouterr().err
    assert world.env.read_bytes() == secrets_before


def test_delete_data_asks_first_and_a_no_removes_nothing(world, monkeypatch):
    _installed(world)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "no")

    assert _srv("uninstall", "--delete-data") != 0

    assert world.volume and world.env.is_file()
    assert not [r for r in world.runs if "down" in r]
    assert server_mod.helper_unit_path("systemd").exists()


def test_delete_data_without_a_terminal_needs_yes(world, monkeypatch):
    _installed(world)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert _srv("uninstall", "--delete-data") != 0
    assert world.volume and world.env.is_file()


def test_delete_data_after_confirmation_removes_volume_and_env_file(world, monkeypatch):
    _installed(world)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "delete")

    assert _srv("uninstall", "--delete-data") == 0

    downs = [r for r in world.runs if "down" in r]
    assert downs and "-v" in downs[0]
    assert not world.volume
    assert not world.env.exists() and not world.root.exists()
    assert not server_mod.helper_unit_path("systemd").exists()
    assert not harness_mod.unit_path("systemd").exists()


def test_uninstall_on_macos_boots_out_both_launch_agents(world):
    world.platform = "darwin"
    _installed(world)
    helper = server_mod.helper_unit_path("launchd")
    assert helper.exists()
    harness_mod.unit_path("launchd").parent.mkdir(parents=True, exist_ok=True)
    harness_mod.unit_path("launchd").write_text("<plist/>")

    assert _srv("uninstall") == 0

    boots = [r for r in world.svc if r[:2] == ["launchctl", "bootout"]]
    assert any(r[-1].endswith(server_mod.HELPER_LABEL) for r in boots)
    assert any(r[-1].endswith(harness_mod.LABEL) for r in boots)
    assert not helper.exists() and not harness_mod.unit_path("launchd").exists()


# ---- status -----------------------------------------------------------------------------------


def test_status_prints_bind_address_with_ports_from_the_env_file(world, capsys):
    _installed(world)
    # Ports live only in the env file: edit them there and status follows.
    text = world.env.read_text().replace("WEB_PORT=8080", "WEB_PORT=9080")
    text = text.replace("WEB_HTTPS_PORT=8443", "WEB_HTTPS_PORT=9443")
    world.env.write_text(text.replace("API_PORT=8000", "API_PORT=9000"))
    capsys.readouterr()

    assert _srv("status") == 0

    out = capsys.readouterr().out
    assert "web 127.0.0.1:9080, HTTPS 127.0.0.1:9443, API 127.0.0.1:9000" in out
    assert "update helper: running" in out
    assert "harness bridge: running" in out
    assert str(world.root / "compose") in out and str(world.root / "src") in out
    assert "container api: running (healthy)" in out


def test_status_with_lan_shows_all_interfaces(world, capsys):
    _installed(world, "--lan")
    capsys.readouterr()
    assert _srv("status", json_out=True) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["web"] == "0.0.0.0:8080" and st["api"] == "0.0.0.0:8000"
    assert st["https"] == "0.0.0.0:8443" and st["https_port"] == 8443


def test_status_reports_stopped_services(world, capsys):
    _installed(world)
    world.active.clear()
    capsys.readouterr()
    _srv("status")
    out = capsys.readouterr().out
    assert "update helper: installed" in out and "but not running" in out
    assert "harness bridge: installed" in out


def test_status_with_no_containers_gives_the_start_command_as_a_fix(world, capsys):
    _installed(world)
    st = server_mod.status()
    out = output.render(server_mod.status_layout({**st, "containers": [], "healthy": False}))
    assert "NOT healthy" in out.splitlines()[0]
    assert "  - no containers" in out and "    gban server start  # start the stack" in out


def test_status_without_an_install_says_so(world, capsys):
    assert _srv("status") == 1
    assert "gban server install" in capsys.readouterr().err


# ---- stop / start -----------------------------------------------------------------------------


def test_stop_then_start(world, capsys):
    _installed(world)
    assert _srv("stop") == 0
    assert any(r[-1] == "stop" for r in world.runs if r[:2] == ["docker", "compose"])
    assert _srv("start") == 0
    assert any("up" in r for r in world.runs if r[:2] == ["docker", "compose"])


def test_start_with_a_port_held_by_another_process_names_it(world, monkeypatch, capsys):
    _installed(world)
    world.stack = False  # our containers are down: whatever holds 8080 is someone else
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 8080)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "nginx (pid 42)")
    capsys.readouterr()

    assert _srv("start") != 0

    err = capsys.readouterr().err
    assert "Port taken" in err and "8080" in err and "nginx (pid 42)" in err
    assert not [r for r in world.runs if r[:2] == ["docker", "compose"] and "up" in r]


def test_start_with_a_port_held_by_our_own_containers_proceeds(world, monkeypatch):
    _installed(world)
    assert world.stack
    monkeypatch.setattr(server_mod, "_port_free",
                        lambda port, host: port not in (8080, 8000, 8443))
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "com.docker.backend (pid 7)")

    assert _srv("start") == 0
    assert [r for r in world.runs if r[:2] == ["docker", "compose"] and "up" in r]


def test_start_re_adds_a_missing_port_and_changes_nothing_else(world):
    _installed(world)
    kept = [l for l in world.env.read_text().splitlines() if not l.startswith("API_PORT=")]
    world.env.write_text("\n".join(kept) + "\n")
    before = world.env.read_bytes()

    assert _srv("start") == 0

    after = world.env.read_bytes()
    assert after == before + b"API_PORT=8000\n"


def test_start_with_the_https_port_held_by_another_process_names_it(world, monkeypatch, capsys):
    _installed(world)
    world.stack = False
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 8443)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "nginx (pid 42)")
    capsys.readouterr()

    assert _srv("start") != 0

    err = capsys.readouterr().err
    assert "Port taken: the HTTPS port 8443" in err and "--https-port" in err
    assert not [r for r in world.runs if r[:2] == ["docker", "compose"] and "up" in r]


def test_start_checks_the_https_port_from_the_env_file_not_the_default(world, monkeypatch, capsys):
    _installed(world)
    world.stack = False
    lines = [l for l in world.env.read_text().splitlines() if not l.startswith("WEB_HTTPS_PORT=")]
    world.env.write_text("\n".join(lines) + "\nWEB_HTTPS_PORT=9443\n")
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 9443)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "nginx (pid 42)")
    capsys.readouterr()

    assert _srv("start") != 0

    err = capsys.readouterr().err
    assert "Port taken: the HTTPS port 9443" in err and "--https-port" in err
    assert not [r for r in world.runs if r[:2] == ["docker", "compose"] and "up" in r]


def test_start_re_adds_a_missing_https_port_with_its_default(world):
    _installed(world)
    kept = [l for l in world.env.read_text().splitlines() if not l.startswith("WEB_HTTPS_PORT=")]
    world.env.write_text("\n".join(kept) + "\n")
    before = world.env.read_bytes()

    assert _srv("start") == 0

    assert world.env.read_bytes() == before + b"WEB_HTTPS_PORT=8443\n"
