"""GRPH-2625 — `gban doctor` names the install command for the box's channel.

The channel is read from `GET /health`. A missing or unreadable value is UNKNOWN
and names no command: `@latest` alone would read as Stable. A gban whose own
version is on the other channel says so and still exits 0.
"""
from __future__ import annotations

import pytest

from gban import config, doctor


@pytest.mark.parametrize("version, channel", [
    ("0.8.44", "stable"),
    ("0.18.76", "stable"),
    ("1.2.3.post1", "stable"),
    ("1.2.3a1", "beta"),
    ("1.2.3rc1", "beta"),
    ("1.2.3a1.post1", "beta"),
    ("1.0.dev1", "unknown"),
    ("0+not-installed", "unknown"),
    ("", "unknown"),
    ("dev", "unknown"),
])
def test_version_channel_agrees_with_the_fleet_copy(version, channel):
    assert doctor.version_channel(version) == channel


def test_install_commands():
    assert doctor.install_command("stable", "graphban-cli") == "uv tool install graphban-cli@latest"
    assert doctor.install_command("stable", "graphban-fleet") == "uv tool install graphban-fleet@latest"
    assert (doctor.install_command("beta", "graphban-cli")
            == "uv tool install --prerelease if-necessary-or-explicit graphban-cli@latest")
    assert (doctor.install_command("beta", "graphban-fleet")
            == "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest")
    assert doctor.install_command("unknown", "graphban-cli") == ""
    assert "uv tool install" not in doctor.install_command("nope", "graphban-fleet")
    # GRPH-2672: `allow` applies to every dependency, not just the named package — it
    # resolved httpx 1.0.dev6 (no ReadTimeout) and killed every gbfleet command at import.
    assert "--prerelease allow" not in doctor.install_command("beta", "graphban-cli")
    assert "--prerelease allow" not in doctor.install_command("beta", "graphban-fleet")


class _Health:
    def __init__(self, health, error=None):
        self.health = health
        self.error = error

    def call(self, method, path, body=None):
        if path == "/health":
            if self.error is not None:
                raise self.error
            return self.health
        if path.startswith("/api/auth/me"):
            return {"email": "alex@example.com"}
        return {"agents": []}


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(tmp_path / "claude.json"))
    monkeypatch.setenv("GROK_CONFIG_PATH", str(tmp_path / "grok" / "config.toml"))
    monkeypatch.chdir(tmp_path)
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV, doctor.SUPERVISOR_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _run(monkeypatch, home, server):
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: server)
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    return doctor.run("http://gb.invalid", "core", "", repo=home)


def _channel(lines):
    found = [line for line in lines if line["name"] == "release channel"]
    assert len(found) == 1, lines
    return found[0]


def test_doctor_names_the_stable_command(home, monkeypatch):
    monkeypatch.setattr(doctor, "_installed_cli_version", lambda: "0.8.44")
    lines, code = _run(monkeypatch, home, _Health({"release_channel": "stable", "status": "ok"}))
    row = _channel(lines)
    assert row["status"] == "PASS" and row["side"] == "ledger"
    assert "this box is on stable" in row["detail"]
    assert "`uv tool install graphban-fleet@latest`" in row["detail"]
    assert "`uv tool install graphban-cli@latest`" in row["detail"]
    assert "--prerelease" not in row["detail"]
    assert code == 0


def test_doctor_names_both_when_gban_and_the_box_differ(home, monkeypatch):
    monkeypatch.setattr(doctor, "_installed_cli_version", lambda: "0.8.44")
    lines, code = _run(monkeypatch, home, _Health({"release_channel": "beta"}))
    row = _channel(lines)
    assert row["status"] == "PASS"
    assert "this gban is on stable and this box is on beta" in row["detail"]
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest" in row["detail"]
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-cli@latest" in row["detail"]
    assert "still runs" in row["detail"]
    assert code == 0


def test_an_unreadable_health_is_unknown_and_names_no_command(home, monkeypatch):
    lines, code = _run(monkeypatch, home, _Health({"status": "ok"}))
    row = _channel(lines)
    assert row["status"] == "UNKNOWN"
    assert "did not say" in row["detail"]
    assert "uv tool install" not in row["detail"]
    assert code == 0

    lines, code = _run(monkeypatch, home, _Health(None, error=RuntimeError("down")))
    row = _channel(lines)
    assert row["status"] == "UNKNOWN"
    assert "uv tool install" not in row["detail"]
    assert code == 0
