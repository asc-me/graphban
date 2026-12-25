"""The harness setup step (GRPH-2125): `gban setup` installs, starts and checks the harness
bridge when the server is on this computer, and the report that follows carries its token.

No test here installs a real service: the installer, the health call and the probe are
passed in, and the no-harness path never reaches them.
"""
from __future__ import annotations

import json

import pytest

from gban import config, harness as harness_mod, machine as machine_mod, setup as setup_mod
from gban.doctor import FAIL, PASS, UNKNOWN, _line

LOCAL = "http://localhost:8000"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
    return tmp_path


class _Projects:
    """A session that can list the one project these tests name (GRPH-3047: a named project
    is checked against the readable ones before setup runs)."""

    def call(self, method, path, body=None):
        assert (method, path) == ("GET", "/api/projects"), (method, path)
        return [{"id": "core", "name": "Core", "tag": "CORE"}]


def _never(*a, **k):
    pytest.fail("touched the service or the bridge with no harness to serve")


def _installer(calls):
    def install():
        calls.append("install")
        harness_mod.mint_token(harness_mod.DEFAULT_PORT)
        return harness_mod.unit_path("launchd"), []
    return install


# ---- no harness ----------------------------------------------------------------------------


def test_no_harness_cli_says_so_and_installs_nothing():
    lines = setup_mod.harness_step(LOCAL, which=lambda b: None, installer=_never,
                                   healthy=_never, prober=_never)

    assert [l["status"] for l in lines] == [UNKNOWN], "a missing harness is never a FAIL"
    assert "No locally installed harness detected" in lines[0]["detail"]
    assert "gban harness install" in lines[0]["detail"], "says how to add one later"


def test_no_harness_wording_matches_the_wizard_row():
    """GRPH-2120: the terminal and the wizard say the same thing."""
    from pathlib import Path

    web = Path(__file__).resolve().parents[2] / "web/src/features/onboarding/harnessChoices.ts"
    if not web.exists():
        pytest.skip("web tree not in this checkout")
    assert f'"{harness_mod.NO_HARNESS}"' in web.read_text()


def test_setup_with_no_harness_cli_succeeds_and_prints_no_harness(tmp_path, monkeypatch, capsys):
    """THE ACCEPTANCE: through the verb, against a server on this computer, with no harness
    CLI on PATH — exit 0 and the line in the summary."""
    from gban import cli as cli_mod

    here = tmp_path / "proj"
    here.mkdir()
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": _Projects())
    monkeypatch.setattr(setup_mod, "run", lambda client, url, project, repo, **kw: (
        [_line("config", PASS, "written", "x")], 0, {}))
    monkeypatch.setattr(harness_mod, "install", _never)

    code = cli_mod.main(["--server", LOCAL, "--project", "core", "setup", "--no-report"])

    assert code == 0
    assert "No locally installed harness detected" in capsys.readouterr().out


# ---- a harness present ---------------------------------------------------------------------


def test_a_signed_in_harness_installs_starts_and_confirms_health():
    calls = []
    lines = setup_mod.harness_step(
        LOCAL, which=lambda b: f"/bin/{b}" if b == "claude" else None,
        installer=_installer(calls), healthy=lambda port, token: harness_mod.RUNNING,
        prober=lambda name: {"state": "available", "detail": ""})

    assert calls == ["install"]
    assert [(l["name"], l["status"]) for l in lines] == [
        ("harness bridge", PASS), ("harness claude", PASS)]
    assert harness_mod.stored_token(), "the bridge token was minted"


def test_installed_but_not_signed_in_names_the_fix_and_is_not_a_failure():
    lines = setup_mod.harness_step(
        LOCAL, which=lambda b: f"/bin/{b}" if b in ("claude", "grok") else None,
        installer=_installer([]), healthy=lambda port, token: harness_mod.RUNNING,
        prober=lambda name: {"state": "not_signed_in" if name == "grok" else "available",
                             "detail": ""})

    grok = next(l for l in lines if l["name"] == "harness grok")
    assert grok["status"] == UNKNOWN
    assert "grok login" in grok["detail"]
    assert all(l["status"] != FAIL for l in lines)


def test_codex_alone_is_not_a_harness_to_serve():
    """Codex is detected, never offered (D6): it alone is the no-harness case."""
    lines = setup_mod.harness_step(LOCAL, which=lambda b: "/bin/codex" if b == "codex" else None,
                                   installer=_never, healthy=_never, prober=_never)
    assert harness_mod.NO_HARNESS in lines[0]["detail"]


def test_a_refused_service_manager_does_not_fail_setup():
    def refuse():
        raise harness_mod.Refused("no launchctl on PATH")

    lines = setup_mod.harness_step(LOCAL, which=lambda b: "/bin/claude", installer=refuse,
                                   healthy=_never, prober=_never)
    assert [l["status"] for l in lines] == [UNKNOWN]
    assert "no launchctl" in lines[0]["detail"]


def test_a_port_held_by_something_else_is_a_failure(monkeypatch):
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "nginx (pid 7)")
    lines = setup_mod.harness_step(LOCAL, which=lambda b: "/bin/claude", installer=_installer([]),
                                   healthy=lambda port, token: harness_mod.TAKEN, prober=_never)
    assert lines[-1]["status"] == FAIL and "nginx" in lines[-1]["detail"]


def test_no_install_installs_nothing():
    lines = setup_mod.harness_step(LOCAL, install=False, which=lambda b: "/bin/claude",
                                   installer=_never, healthy=_never, prober=_never)
    assert lines[0]["status"] == UNKNOWN and "--no-install" in lines[0]["detail"]


def test_a_server_elsewhere_gets_no_bridge_here():
    """P106 D1: only the server's own host may use the bridge."""
    assert setup_mod.harness_step("https://graphban.example.com", local=False,
                                  which=lambda b: "/bin/claude", installer=_never,
                                  healthy=_never, prober=_never) == []


def test_the_report_after_the_step_carries_the_bridge_token(monkeypatch):
    """GRPH-2084: the report setup sends next is what lets the server offer the harness."""
    setup_mod.harness_step(LOCAL, which=lambda b: "/bin/claude", installer=_installer([]),
                           healthy=lambda port, token: harness_mod.RUNNING,
                           prober=lambda name: {"state": "available", "detail": ""})
    # payload forwards probe_offered; the double has to take it or the token is never read.
    monkeypatch.setattr(machine_mod, "_harnesses", lambda chosen=None, **_kw: [])
    monkeypatch.setattr(machine_mod, "roster", lambda: {
        "entries": [], "source": "gban", "version": "0.8.x",
        "note": "list from gban 0.8.x — install gbfleet for the full list"})
    monkeypatch.setattr(machine_mod, "_gbfleet_version", lambda: "")

    assert machine_mod.payload("core", [])["bridge_token"] == harness_mod.stored_token()


def test_setup_runs_the_step_before_it_reports(tmp_path, monkeypatch):
    from gban import cli as cli_mod

    here = tmp_path / "proj"
    here.mkdir()
    monkeypatch.chdir(here)
    order = []
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": _Projects())
    monkeypatch.setattr(setup_mod, "run", lambda client, url, project, repo, **kw: (
        [_line("config", PASS, "written", "x")], 0, {}))
    monkeypatch.setattr(setup_mod, "harness_step",
                        lambda url, install=True: order.append(("step", url)) or [])
    monkeypatch.setattr(machine_mod, "send",
                        lambda url, project, lines, **kw: order.append(("send", url)) or [])

    assert cli_mod.main(["--server", LOCAL, "--project", "core", "setup"]) == 0
    assert order == [("step", LOCAL), ("send", LOCAL)]


# ---- which server is local -----------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://127.0.0.1:8080",
                                 "http://[::1]:8000", "http://app.localhost"])
def test_loopback_servers_are_local(url):
    assert setup_mod.server_is_local(url, resolve=_never, local=_never)


def test_a_name_resolving_to_this_machine_is_local():
    resolve = lambda host, port: [(0, 0, 0, "", ("192.168.1.20", 0))]
    assert setup_mod.server_is_local("http://box.lan:8000", resolve=resolve,
                                     local=lambda: {"192.168.1.20"})
    assert not setup_mod.server_is_local("http://box.lan:8000", resolve=resolve,
                                         local=lambda: {"192.168.1.21"})


def test_an_unresolvable_server_is_not_local():
    def resolve(host, port):
        raise OSError("no such host")

    assert not setup_mod.server_is_local("http://gb.invalid", resolve=resolve, local=set)
    assert not setup_mod.server_is_local("", resolve=_never, local=_never)


def test_wait_healthy_waits_for_the_service_and_not_for_a_stranger():
    states = iter([harness_mod.NOT_RUNNING, harness_mod.NOT_RUNNING, harness_mod.RUNNING])
    assert harness_mod.wait_healthy(1, "t", check=lambda p, t: next(states),
                                    sleep=lambda s: None) == harness_mod.RUNNING
    seen = []
    assert harness_mod.wait_healthy(1, "t", check=lambda p, t: seen.append(1) or harness_mod.TAKEN,
                                    sleep=_never) == harness_mod.TAKEN
    assert seen == [1]
