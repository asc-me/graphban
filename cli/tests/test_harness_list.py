"""GRPH-2764: `gban harness list` prints the roster, installed first.

The server is fake. The command, the order, and the tier it prints are real.
"""
from __future__ import annotations

import json
import time

import pytest

from gban import config, machine
from gban.cli import main

_AGY_INSTALL = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
_CELLS = [
    {"harness": "claude", "tier": "frontier", "effective_model": "opus",
     "packaged_model": "not-this"},
    {"harness": "claude", "tier": "cheap", "effective_model": "sonnet"},
    {"harness": "agy", "tier": "s", "effective_model": "gemini"},
    {"harness": "codex", "tier": "cheap", "effective_model": "gpt-5.1"},
]


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


class _Server:
    def __init__(self, body):
        self.body = body
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/api/fleet/tier-map"):
            return self.body
        if method == "POST" and path == "/api/machines/report":
            return {}
        raise AssertionError((method, path))


def _no_gbfleet(monkeypatch):
    monkeypatch.setattr(machine, "_read_gbfleet_roster", lambda: {"ok": False, "installed": False})
    monkeypatch.setattr(machine, "_version", lambda dist: "")


def _binaries(monkeypatch):
    present = {"claude": "/bin/claude", "codex": "/bin/codex"}
    monkeypatch.setattr(machine.shutil, "which", lambda binary: present.get(binary))
    monkeypatch.setattr(machine, "_binary_version",
                        lambda exe: "9.9.9" if exe == "/bin/claude" else "")


def _rows(out: str) -> list[str]:
    """The lines under Details, without the layout's indent (PRD-151)."""
    return [line[2:] if line.startswith("  ") else line for line in out.splitlines()]


def _line(out: str, name: str) -> str:
    hits = [line for line in _rows(out) if line.startswith(name + "  ")]
    assert len(hits) == 1, out
    return hits[0]


def _names(out: str) -> list[str]:
    skip = ("list from ", "UNKNOWN", " ", "Details:")
    return [line.split()[0] for line in _rows(out)
            if line and not line.startswith(skip)]


def test_list_prints_installed_first_then_the_install_command_and_the_tier(
        home, monkeypatch, capsys):
    """The acceptance clause: installed first, not-installed with their install
    command, and the tier each serves from the tier map. The server is fake."""
    config.save_settings(url="http://box.example", project="core")
    _no_gbfleet(monkeypatch)
    _binaries(monkeypatch)
    monkeypatch.setattr(machine, "probe", lambda name: {
        "state": "available", "detail": "pong", "tested_at": "2023-11-14T22:13:20+00:00"})
    server = _Server({"cells": _CELLS, "rows": [], "overridden": True})
    monkeypatch.setattr(machine, "authenticated", lambda url, act="": server)

    code = main(["harness", "list"])
    out = capsys.readouterr().out

    assert code == 0
    assert _names(out) == [
        "claude", "codex", "agy", "cursor-agent", "dsh", "gbagent", "grok", "opencode",
        "qwen-code"]
    assert _line(out, "claude") == (
        "claude  9.9.9  available  tested 2023-11-14T22:13:20+00:00  "
        "cheap · claude:sonnet, frontier · claude:opus")
    assert _line(out, "codex") == (
        "codex  version not reported  not_tested  cheap · codex:gpt-5.1")
    assert _line(out, "agy") == (
        f"agy  not installed  not_installed  s · agy:gemini  {_AGY_INSTALL}")
    assert _line(out, "grok") == (
        "grok  not installed  not_installed  serves no tier  "
        "curl -fsSL https://x.ai/cli/install.sh | bash")
    assert "tier map not read" not in out
    assert server.calls == [("GET", "/api/fleet/tier-map?project_id=core", None)]


def test_an_unread_tier_map_is_not_a_harness_that_serves_nothing(home, monkeypatch, capsys):
    _no_gbfleet(monkeypatch)
    _binaries(monkeypatch)
    monkeypatch.setattr(machine, "probe", lambda name: {"state": "not_tested", "detail": ""})

    code = main(["harness", "list"])
    out = capsys.readouterr().out

    assert code == 0
    assert "serves no tier" not in out
    assert out.count("tier map not read") == 9
    assert "UNKNOWN" in out
    assert "no server configured" in out
    assert "(no server configured)" in out


def test_a_reply_that_is_not_a_tier_map_is_not_read(home, monkeypatch, capsys):
    config.save_settings(url="http://box.example", project="core")
    _no_gbfleet(monkeypatch)
    _binaries(monkeypatch)
    monkeypatch.setattr(machine, "probe", lambda name: {"state": "not_tested", "detail": ""})
    server = _Server({"ok": True})
    monkeypatch.setattr(machine, "authenticated", lambda url, act="": server)

    code = main(["harness", "list"])
    out = capsys.readouterr().out

    assert code == 0
    assert "serves no tier" not in out
    assert "tier map not read" in out
    assert "not a tier map" in out


def test_an_empty_tier_map_says_serves_no_tier(home, monkeypatch, capsys):
    config.save_settings(url="http://box.example", project="core")
    _no_gbfleet(monkeypatch)
    _binaries(monkeypatch)
    monkeypatch.setattr(machine, "probe", lambda name: {"state": "not_tested", "detail": ""})
    server = _Server({"cells": []})
    monkeypatch.setattr(machine, "authenticated", lambda url, act="": server)

    code = main(["harness", "list"])
    out = capsys.readouterr().out

    assert code == 0
    assert "tier map not read" not in out
    assert out.count("serves no tier") == 9
    assert "UNKNOWN" not in out


def test_json_leaves_tiers_null_when_the_map_was_not_read(home, monkeypatch, capsys):
    _no_gbfleet(monkeypatch)
    _binaries(monkeypatch)
    monkeypatch.setattr(machine, "probe", lambda name: {"state": "not_tested", "detail": ""})

    code = main(["--json", "harness", "list"])
    body = json.loads(capsys.readouterr().out)

    assert code == 0
    assert body["tier_map"]["read"] is False
    assert body["tier_map"]["reason"] == "no server configured"
    assert body["harnesses"]
    assert all(row["tiers"] is None for row in body["harnesses"])


def test_rescan_redetects_and_sends_a_harness_report(home, monkeypatch, capsys):
    """A cached probe is what `list` shows. `--rescan` asks again and posts that
    fresh report, without replacing the doctor: `lines` stays empty and
    `harness_only` is set."""
    config.save_settings(url="http://box.example", project="core")
    _no_gbfleet(monkeypatch)
    _binaries(monkeypatch)
    config._write(home / machine.PROBE_CACHE_FILE, {
        "claude": {"state": "error", "detail": "stale", "at": time.time(),
                   "tested_at": "2000-01-01T00:00:00+00:00"}})
    probed = []

    def _bridge(name):
        probed.append(name)
        return {"state": "available", "detail": "fresh"}

    monkeypatch.setattr(machine, "_probe_bridge", _bridge)
    server = _Server({"cells": _CELLS})
    monkeypatch.setattr(machine, "authenticated", lambda url, act="": server)

    code = main(["harness", "list"])
    out = capsys.readouterr().out
    assert code == 0
    assert "error" in _line(out, "claude")
    assert "tested 2000-01-01T00:00:00+00:00" in _line(out, "claude")
    assert probed == []
    assert [call[0] for call in server.calls] == ["GET"]

    code = main(["harness", "list", "--rescan"])
    out = capsys.readouterr().out
    claude = _line(out, "claude")
    assert code == 0
    assert "available" in claude
    assert "tested 2000-01-01" not in claude
    assert probed == ["claude"]
    posts = [call for call in server.calls if call[0] == "POST"]
    assert len(posts) == 1
    assert posts[0][1] == "/api/machines/report"
    body = posts[0][2]
    assert body["harness_only"] is True
    assert body["lines"] == []
    assert body["project"] == "core"
    row = {item["name"]: item for item in body["harnesses"]}["claude"]
    assert row["state"] == "available"
    assert row["tested_at"]
