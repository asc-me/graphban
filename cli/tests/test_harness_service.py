"""GRPH-2054 (P106 Bridge — service and binding): the bridge binds loopback and the Docker
gateway only, refuses a wildcard or LAN address before opening a socket, re-resolves the
gateway on every start, and installs as a service that restarts it when it cannot bind."""
from __future__ import annotations

import io
import plistlib
import socket
import threading
import urllib.error
import urllib.request

import pytest

from gban import cli, config, doctor, harness


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gban"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(harness.Path, "home", classmethod(lambda cls: tmp_path))
    return tmp_path


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _no_gateway():
    raise AssertionError("the gateway must not be resolved for a loopback-only bind")


# --- which addresses -------------------------------------------------------------------------

def test_docker_desktop_binds_loopback_only():
    for platform in ("darwin", "win32"):
        assert harness.bind_hosts(platform=platform, gateway=_no_gateway) == ["127.0.0.1"]


def test_linux_binds_loopback_plus_the_docker_bridge():
    assert harness.bind_hosts(platform="linux", gateway=lambda: "172.17.0.1") == [
        "127.0.0.1", "172.17.0.1"]


def test_linux_re_resolves_the_gateway_on_every_start():
    seen = iter(["172.17.0.1", "172.18.0.1"])
    first = harness.bind_hosts(platform="linux", gateway=lambda: next(seen))
    second = harness.bind_hosts(platform="linux", gateway=lambda: next(seen))
    assert first[1] == "172.17.0.1" and second[1] == "172.18.0.1"


def test_linux_without_a_docker_bridge_refuses_so_the_service_retries():
    with pytest.raises(harness.Refused, match="retries"):
        harness.bind_hosts(platform="linux", gateway=lambda: "")


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "*"])  # nosec B104
def test_a_wildcard_is_refused_on_every_platform(host):
    for platform in ("darwin", "linux"):
        with pytest.raises(harness.Refused, match="every interface"):
            harness.bind_hosts([host] if host else [""], platform=platform,
                               gateway=lambda: "172.17.0.1")


@pytest.mark.parametrize("host", ["192.168.1.5", "10.0.0.7", "8.8.8.8", "my-laptop.local"])
def test_a_lan_or_public_address_is_refused(host):
    for platform in ("darwin", "linux"):
        with pytest.raises(harness.Refused, match="not loopback and not the Docker gateway"):
            harness.bind_hosts([host], platform=platform, gateway=lambda: "172.17.0.1")


def test_the_gateway_is_allowed_on_linux_only():
    assert harness.bind_hosts(["172.17.0.1"], platform="linux",
                              gateway=lambda: "172.17.0.1") == ["172.17.0.1"]
    with pytest.raises(harness.Refused):
        harness.bind_hosts(["172.17.0.1"], platform="darwin", gateway=lambda: "172.17.0.1")


def test_configured_hosts_are_checked_like_passed_ones(home):
    config._write(harness.state_path(), {"token": "gbh_t", "hosts": ["0.0.0.0"]})  # nosec B104
    with pytest.raises(harness.Refused):
        harness.bind_hosts(platform="darwin")


def test_docker_gateway_parses_ip_then_falls_back_to_docker():
    def ip_ok(argv):
        return "5: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\n" \
            if argv[0] == "ip" else ""
    assert harness.docker_gateway(ip_ok) == "172.17.0.1"

    def docker_only(argv):
        return "172.19.0.1 \n" if argv[0] == "docker" else ""
    assert harness.docker_gateway(docker_only) == "172.19.0.1"
    assert harness.docker_gateway(lambda argv: "") == ""


# --- serve ------------------------------------------------------------------------------------

def test_serve_refuses_a_wildcard_before_opening_any_socket(home, monkeypatch):
    monkeypatch.setattr(harness, "bind", lambda *a, **k: pytest.fail("bound a socket"))
    err = io.StringIO()
    assert harness.serve(host="0.0.0.0", port=_free_port(), token="gbh_t", stream=err) == 1  # nosec B104
    assert "every interface" in err.getvalue()


def test_serve_on_linux_without_docker_exits_nonzero(home, monkeypatch):
    monkeypatch.setattr(harness, "bind", lambda *a, **k: pytest.fail("bound a socket"))
    err = io.StringIO()
    assert harness.serve(port=_free_port(), token="gbh_t", stream=err, platform="linux",
                         gateway=lambda: "") == 1
    assert "docker0" in err.getvalue()


def test_an_address_not_up_yet_exits_nonzero_and_closes_what_it_bound(home):
    # 127.0.0.1 binds; a gateway that is not on this machine cannot — EADDRNOTAVAIL, exit 1
    # for the service to retry, and loopback is not left bound.
    port = _free_port()
    err = io.StringIO()
    code = harness.serve(port=port, token="gbh_t", stream=err, platform="linux",
                         gateway=lambda: "203.0.113.9")
    assert code == 1 and "cannot bind 203.0.113.9" in err.getvalue()
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))  # free again


def test_serve_answers_on_loopback_and_still_needs_the_token(home):
    port = _free_port()
    got: dict = {}
    ready = threading.Event()

    def on_ready(servers):
        got["servers"] = servers
        ready.set()

    t = threading.Thread(target=harness.serve, kwargs=dict(
        port=port, token="gbh_t", stream=io.StringIO(), platform="darwin", ready=on_ready),
        daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        assert [s.server_address[0] for s in got["servers"]] == ["127.0.0.1"]
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3)
        assert exc.value.code == 401
        assert harness.health(port, "gbh_t") == harness.RUNNING
    finally:
        got["servers"][0].shutdown()
        t.join(5)


# --- the service ------------------------------------------------------------------------------

def test_launchd_unit_restarts_on_failure_and_holds_no_token(home):
    calls = []
    harness.mint_token()
    unit, warnings = harness.install(kind="launchd", path_env="/usr/bin:/bin",
                                     gban=["/opt/gban"], run=lambda c: calls.append(c) or (0, ""),
                                     platform="darwin")
    assert warnings == []
    job = plistlib.loads(unit.read_bytes())
    assert job["ProgramArguments"] == ["/opt/gban", "harness", "serve"]
    assert job["RunAtLoad"] is True and job["KeepAlive"] == {"SuccessfulExit": False}
    assert harness.stored_token() not in unit.read_text()
    assert any(c[:2] == ["launchctl", "bootstrap"] for c in calls)


def test_systemd_unit_restarts_on_failure_forever(home):
    calls = []
    unit, _ = harness.install(kind="systemd", port=19999, path_env="/usr/bin",
                              gban=["/opt/gban"], run=lambda c: calls.append(c) or (0, ""),
                              platform="linux", gateway=lambda: "172.17.0.1")
    text = unit.read_text()
    assert unit.name == harness.UNIT
    assert "Restart=on-failure" in text and "StartLimitIntervalSec=0" in text
    assert "ExecStart=/opt/gban harness serve" in text
    assert harness.stored_token() and harness.stored_token() not in text
    assert harness.stored_port() == 19999
    assert ["systemctl", "--user", "enable", "--now", harness.UNIT] in calls


def test_install_refuses_a_wildcard_and_writes_nothing(home):
    with pytest.raises(harness.Refused):
        harness.install(kind="systemd", hosts=["0.0.0.0"], path_env="/usr/bin",  # nosec B104
                        gban=["/opt/gban"], run=lambda c: (0, ""), platform="linux",
                        gateway=lambda: "172.17.0.1")
    assert not harness.unit_path("systemd").exists()
    assert not harness.stored_token()


def test_uninstall_removes_the_unit_and_keeps_the_token(home):
    harness.install(kind="systemd", path_env="/usr/bin", gban=["/opt/gban"],
                    run=lambda c: (0, ""), platform="linux")
    token = harness.stored_token()
    assert harness.uninstall(kind="systemd", run=lambda c: (0, "")) == [
        str(harness.unit_path("systemd"))]
    assert harness.stored_token() == token


# --- doctor and the CLI -----------------------------------------------------------------------

def test_doctor_fails_a_configured_wildcard(home):
    config._write(harness.state_path(), {"token": "gbh_t", "hosts": ["0.0.0.0"]})  # nosec B104
    lines = doctor.bridge_lines(port=_free_port())
    assert lines[0]["status"] == doctor.FAIL and "refused" in lines[0]["detail"]


def test_doctor_points_at_install_when_nothing_runs(home):
    harness.mint_token()
    lines = doctor.bridge_lines(port=_free_port())
    assert lines[0]["status"] == doctor.UNKNOWN and "gban harness install" in lines[0]["detail"]


def test_cli_serve_refuses_a_lan_host(home, capsys):
    harness.mint_token()
    code = cli.main(["harness", "serve", "--host", "192.168.1.5", "--port", str(_free_port())])
    assert code == 1
    assert "refusing to bind 192.168.1.5" in capsys.readouterr().err
