"""GRPH-2625 — gbfleet follows the box's channel, and a mismatch does not refuse the run.

Accept: `gbfleet doctor` names the install command for the box's channel, and a fleet
on a different channel from its box is reported but still runs. The only refusal stays
a box older than `RELEASED_WITH`.
"""
from __future__ import annotations

import io
import json

import httpx
import pytest

from gbfleet import doctor, server_compat
from gbfleet.client import Graphban
from gbfleet.observe import LOG_FILE
from gbfleet.server_compat import (
    CHANNEL_BETA, CHANNEL_STABLE, CHANNEL_UNKNOWN, COMPATIBLE, RELEASED_WITH, TOO_OLD,
    channel_notice, install_command, version_channel,
)
from gbfleet.until import run

from tests.test_server_compat import _newer, _older
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients


@pytest.mark.parametrize("version, channel", [
    ("0.18.76", CHANNEL_STABLE),
    ("0.8.44", CHANNEL_STABLE),
    ("1.2.3", CHANNEL_STABLE),
    ("1.2.3.post1", CHANNEL_STABLE),
    ("1.0-1", CHANNEL_STABLE),
    ("v0.18.76", CHANNEL_STABLE),
    ("1.2.3a1", CHANNEL_BETA),
    ("1.2.3b2", CHANNEL_BETA),
    ("1.2.3rc1", CHANNEL_BETA),
    ("1.2.3.rc1", CHANNEL_BETA),
    ("1.2.3alpha1", CHANNEL_BETA),
    ("1.2.3beta2", CHANNEL_BETA),
    ("1.2.3preview1", CHANNEL_BETA),
    ("1.2.3c1", CHANNEL_BETA),
    ("1.2.3a1.post1", CHANNEL_BETA),  # a pre-release wins over a post segment
    ("1.0.dev1", CHANNEL_UNKNOWN),
    ("1.2.3a1.dev1", CHANNEL_UNKNOWN),
    ("0+not-installed", CHANNEL_UNKNOWN),
    ("1.0+local", CHANNEL_UNKNOWN),
    ("", CHANNEL_UNKNOWN),
    ("dev", CHANNEL_UNKNOWN),
    ("1.2.3a", CHANNEL_UNKNOWN),
])
def test_version_channel(version, channel):
    assert version_channel(version) == channel


def test_version_channel_refuses_a_non_string():
    assert version_channel(None) == CHANNEL_UNKNOWN
    assert version_channel(1) == CHANNEL_UNKNOWN


def test_install_command_names_the_channel_and_nothing_for_unknown():
    assert install_command("stable") == "uv tool install graphban-fleet@latest"
    assert install_command("stable", "graphban-cli") == "uv tool install graphban-cli@latest"
    assert install_command("beta") == "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest"
    assert (install_command("beta", "graphban-cli")
            == "uv tool install --prerelease if-necessary-or-explicit graphban-cli@latest")
    assert install_command("unknown") == ""
    assert install_command("nope") == ""
    assert "uv tool install" not in install_command("")
    # GRPH-2672: `allow` applies to every dependency, not just the named package — it
    # resolved httpx 1.0.dev6 (no ReadTimeout) and killed every gbfleet command at import.
    assert "--prerelease allow" not in install_command("beta")
    assert "--prerelease allow" not in install_command("beta", "graphban-cli")


def test_a_matching_channel_adds_no_sentence():
    assert channel_notice("1.2.3", "stable") == ""
    assert channel_notice("1.2.3b1", "beta") == ""


def test_a_mismatch_names_both_channels_and_the_box_command():
    notice = channel_notice("0.18.76", "beta")
    assert "this gbfleet is on stable and this box is on beta" in notice
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest" in notice
    assert "still runs" in notice


def test_an_unread_box_channel_names_no_command():
    notice = channel_notice("0.18.76", "unknown")
    assert "did not say" in notice and "stable" in notice
    assert "uv tool install" not in notice
    assert channel_notice("0+not-installed", None).startswith("neither")


def test_an_unreadable_fleet_version_still_names_the_box_command():
    notice = channel_notice("0+not-installed", "beta")
    assert "not Stable or Beta" in notice
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest" in notice


class _Info:
    def __init__(self, info):
        self.info = info

    def server_info(self):
        return self.info


def _checked(monkeypatch, *, fleet: str, info: dict):
    monkeypatch.setattr("gbfleet.__version__", fleet)
    return server_compat.check(_Info(info))


def test_a_channel_mismatch_does_not_refuse_a_new_enough_box(monkeypatch):
    verdict = _checked(monkeypatch, fleet="0.18.76", info={
        "name": "graphban", "version": _newer(RELEASED_WITH), "release_channel": "beta",
    })
    assert verdict.outcome == COMPATIBLE and not verdict.refused
    assert verdict.box_channel == "beta" and verdict.fleet_channel == "stable"
    assert "this gbfleet is on stable and this box is on beta" in verdict.detail
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest" in verdict.detail


def test_the_same_channel_leaves_the_version_sentence_alone(monkeypatch):
    verdict = _checked(monkeypatch, fleet="0.18.76", info={
        "name": "graphban", "version": RELEASED_WITH, "release_channel": "stable",
    })
    assert verdict.outcome == COMPATIBLE and not verdict.refused
    assert "this gbfleet is on" not in verdict.detail
    assert verdict.detail == f"box {RELEASED_WITH} is {RELEASED_WITH} or later"


def test_a_missing_channel_is_unknown_and_does_not_refuse(monkeypatch):
    verdict = _checked(monkeypatch, fleet="0.18.76", info={
        "name": "graphban", "version": RELEASED_WITH,
    })
    assert verdict.outcome == COMPATIBLE and not verdict.refused
    assert verdict.box_channel == CHANNEL_UNKNOWN
    assert "did not say" in verdict.detail
    assert "uv tool install" not in verdict.detail


def test_an_older_box_is_still_refused_on_either_channel(monkeypatch):
    old = _older(RELEASED_WITH)
    for channel in ("stable", "beta"):
        verdict = _checked(monkeypatch, fleet="0.18.76", info={
            "name": "graphban", "version": old, "release_channel": channel,
        })
        assert verdict.outcome == TOO_OLD and verdict.refused
        assert old in verdict.detail and RELEASED_WITH in verdict.detail


def _serving(planner, supervisor, version: str, channel: str | None):
    inner = planner.transport

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/mcp":
            body = json.loads(request.content)
            if body.get("method") == "initialize":
                info = {"name": "graphban", "version": version}
                if channel is not None:
                    info["release_channel"] = channel
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                    "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                    "serverInfo": info}})
        return inner.handle_request(request)

    transport = httpx.MockTransport(handler)
    for client in (planner, supervisor):
        client.close()
        client.transport = transport


def test_until_reports_a_mismatch_and_still_runs(git_repo, tmp_path, scripts, state, monkeypatch):
    """The drain's start line is `observe.emit("box")`. A beta box does not exit 2."""
    monkeypatch.setattr("gbfleet.__version__", "0.18.76")
    workspace = tmp_path / "ws"
    calls: list = []
    planner, supervisor = _clients(workspace, calls=calls)
    _serving(planner, supervisor, _newer(RELEASED_WITH), "beta")
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
    )
    assert result.reason == "idle", result.as_json()
    log = (state / LOG_FILE).read_text(encoding="utf-8")
    box = [json.loads(line) for line in log.splitlines() if '"box"' in line]
    assert box, log
    detail = box[0]["detail"]
    assert "this gbfleet is on stable and this box is on beta" in detail
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest" in detail


def test_up_runs_when_the_channel_differs(monkeypatch, tmp_path, git_repo, capsys):
    """A beta box against a stable gbfleet is advice. `up` must not print or exit 2."""
    from gbfleet import cli
    from gbfleet.supervisor import Wave

    monkeypatch.setattr("gbfleet.__version__", "0.18.76")
    seen = {"up": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("method") == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "graphban", "version": _newer(RELEASED_WITH),
                               "release_channel": "beta"}}})
        return httpx.Response(500, text="initialize only")

    def client(*args, **kwargs):
        return Graphban(*args, transport=httpx.MockTransport(handler), **kwargs)

    seats = tmp_path / "seats.txt"
    seats.write_text("WORKER-AAAAAA\n")
    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.setattr(cli, "Graphban", client)
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: (lambda *a, **k: None))
    monkeypatch.setattr(cli, "resolve_wave_base", lambda *a, **k: None)
    monkeypatch.setattr(cli, "report", lambda wave: None)

    def fake_up(*_a, **_k):
        seen["up"] += 1
        return Wave(reason="idle")

    monkeypatch.setattr(cli, "up", fake_up)
    code = cli.main(["up", "--repo", str(git_repo), "--server", "http://gb.invalid",
                     "--seats-file", str(seats), "--adapter", "gbagent"])
    err = capsys.readouterr().err
    assert code == 0, err
    assert seen["up"] == 1
    assert "gbfleet up:" not in err


def _doctor(git_repo, monkeypatch, *, server="", api_key=None, info=None, fleet="0.18.76"):
    monkeypatch.setattr("gbfleet.__version__", fleet)
    if info is not None:
        monkeypatch.setattr(Graphban, "server_info", lambda self: info)
        monkeypatch.setattr(
            Graphban, "call",
            lambda self, tool, /, **kw: {"agents": [], "readable_projects": [], "project_id": "core"},
        )
    return doctor.run(repo=git_repo, server=server, api_key=api_key, out=io.StringIO())


def _channel(report):
    return next(f for f in report.findings if f.name == "release channel")


def test_doctor_names_the_command_and_a_mismatch_is_not_a_failure(git_repo, monkeypatch):
    report = _doctor(
        git_repo, monkeypatch, server="http://gb.invalid", api_key="k", fleet="0.18.76",
        info={"name": "graphban", "version": RELEASED_WITH, "release_channel": "beta"},
    )
    row = _channel(report)
    assert row.status == "PASS"
    assert "this gbfleet is on stable and this box is on beta" in row.detail
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest" in row.detail


def test_doctor_names_the_stable_command_when_the_channels_agree(git_repo, monkeypatch):
    report = _doctor(
        git_repo, monkeypatch, server="http://gb.invalid", api_key="k", fleet="0.18.76",
        info={"name": "graphban", "version": RELEASED_WITH, "release_channel": "stable"},
    )
    row = _channel(report)
    assert row.status == "PASS"
    assert "this gbfleet is on stable and this box is on stable" in row.detail
    assert "`uv tool install graphban-fleet@latest`" in row.detail
    assert "--prerelease" not in row.detail


def test_doctor_does_not_invent_a_command_when_the_box_was_not_read(git_repo, monkeypatch):
    report = _doctor(git_repo, monkeypatch)
    row = _channel(report)
    assert row.status == "UNKNOWN"
    assert "no --server given" in row.detail
    assert "uv tool install" not in row.detail

    report = _doctor(git_repo, monkeypatch, server="http://gb.invalid", api_key=None)
    row = _channel(report)
    assert row.status == "UNKNOWN"
    assert "no key" in row.detail
    assert "uv tool install" not in row.detail


def test_doctor_names_the_command_when_only_the_fleet_version_is_unreadable(git_repo, monkeypatch):
    report = _doctor(
        git_repo, monkeypatch, server="http://gb.invalid", api_key="k", fleet="0+not-installed",
        info={"name": "graphban", "version": RELEASED_WITH, "release_channel": "stable"},
    )
    row = _channel(report)
    assert row.status == "UNKNOWN"
    assert "`uv tool install graphban-fleet@latest`" in row.detail


def test_a_beta_box_switches_the_byte_drift_remedy(git_repo, monkeypatch):
    assert "uv tool install --prerelease if-necessary-or-explicit graphban-fleet@latest" in doctor._reinstall_remedy("beta")
    assert doctor._reinstall_remedy("") == (
        "uv tool install graphban-fleet@latest  (`uv tool upgrade` is a no-op on a pinned "
        "install and says 'Nothing to upgrade', which reads as confirmation)"
    )
    assert doctor._reinstall_remedy("stable") == doctor._reinstall_remedy("")
