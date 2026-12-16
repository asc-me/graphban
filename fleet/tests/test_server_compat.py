"""GRPH-2522 — gbfleet refuses a box older than the CalVer it was released with.

**Accept:** gbfleet refuses to run against a box older than the CalVer it was released with,
and the refusal names both versions. A test covers an older box and the same or a newer one.

The box's version is read where every MCP client reads it, the `initialize` reply's
`serverInfo.version`. A box whose version cannot be read is UNKNOWN — said, and run — never
quietly COMPATIBLE.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from gbfleet import server_compat
from gbfleet.client import Graphban
from gbfleet.server_compat import COMPATIBLE, RELEASED_WITH, TOO_OLD, UNKNOWN, judge, parse_calver
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

BACKEND_VERSION = Path(__file__).resolve().parents[2] / "backend" / "app" / "version.py"


def _older(v: str) -> str:
    y, m, n = parse_calver(v)
    return f"{y}.{m:02d}.{n - 1}" if n > 0 else f"{y - 1}.12.99"


def _newer(v: str) -> str:
    y, m, n = parse_calver(v)
    return f"{y}.{m:02d}.{n + 1}"


# --- the judgement ----------------------------------------------------------------------


def test_released_with_is_a_calver():
    assert parse_calver(RELEASED_WITH) is not None


def test_released_with_is_not_ahead_of_the_box_in_this_tree():
    """A fleet cannot require a box nobody has built. The box source beside this fleet is the
    newest box there is when the fleet is cut from this tree."""
    m = re.search(r'__version__\s*=\s*"([^"]+)"', BACKEND_VERSION.read_text(encoding="utf-8"))
    assert m, f"no __version__ in {BACKEND_VERSION}"
    assert parse_calver(RELEASED_WITH) <= parse_calver(m.group(1)), (
        f"RELEASED_WITH {RELEASED_WITH} is ahead of the box source {m.group(1)}")


def test_released_with_is_one_line_the_release_script_can_stamp():
    """GRPH-2526: `graphban_release.py fleet-bump` rewrites the `RELEASED_WITH = "…"` line in
    place. Exactly one such line, as a plain string literal, or the stamp cannot find it."""
    text = Path(server_compat.__file__).read_text(encoding="utf-8")
    lines = re.findall(r'^RELEASED_WITH\s*=\s*"([^"]*)"\s*$', text, re.M)
    assert lines == [RELEASED_WITH]

def test_an_older_box_is_refused_and_both_versions_are_named():
    verdict = judge("2026.12.3", required="2026.12.47")
    assert verdict.outcome == TOO_OLD and verdict.refused
    assert "2026.12.3" in verdict.detail and "2026.12.47" in verdict.detail


@pytest.mark.parametrize("box", ["2026.12.47", "2026.12.48", "2027.01.1", "2026.12.470"])
def test_the_same_or_a_newer_box_is_compatible(box):
    verdict = judge(box, required="2026.12.47")
    assert verdict.outcome == COMPATIBLE and not verdict.refused


def test_compared_as_numbers_not_strings():
    """`2026.12.5` is older than `2026.12.47`; as strings it sorts after it."""
    assert judge("2026.12.5", required="2026.12.47").outcome == TOO_OLD
    assert judge("2026.9.1", required="2026.12.47").outcome == TOO_OLD
    assert judge("2027.1.1", required="2026.12.47").outcome == COMPATIBLE


@pytest.mark.parametrize("box", [None, "", "0.1.0", "dev", "2026.13.1", {"v": 1}])
def test_an_unreadable_version_is_unknown_not_compatible(box):
    verdict = judge(box, required="2026.12.47")
    assert verdict.outcome == UNKNOWN and not verdict.refused
    assert "2026.12.47" in verdict.detail


# --- asked over the wire ----------------------------------------------------------------


def _box(version: object, *, initialize_status: int = 200):
    """A Graphban client whose server answers `initialize` with `version` (None: no serverInfo)."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        assert body["method"] == "initialize", body
        if initialize_status != 200:
            return httpx.Response(initialize_status, text="nope")
        result: dict = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        if version is not None:
            result["serverInfo"] = {"name": "graphban", "version": version}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    client = Graphban("http://gb.invalid", KEY, transport=httpx.MockTransport(handler))
    return client, seen


def test_check_reads_server_info_version_from_initialize():
    client, seen = _box(_older(RELEASED_WITH))
    verdict = server_compat.check(client)
    assert verdict.outcome == TOO_OLD
    assert [b["method"] for b in seen] == ["initialize"]
    assert seen[0]["params"]["clientInfo"]["name"] == "gbfleet"


def test_check_on_a_box_with_no_server_info_is_unknown():
    client, _ = _box(None)
    assert server_compat.check(client).outcome == UNKNOWN


def test_check_on_a_failed_handshake_is_unknown_with_the_reason():
    client, _ = _box(RELEASED_WITH, initialize_status=404)
    verdict = server_compat.check(client)
    assert verdict.outcome == UNKNOWN and "initialize failed" in verdict.detail


# --- `gbfleet until` refuses before it does anything -----------------------------------


def _serving(planner: Graphban, supervisor: Graphban, version: str) -> None:
    """Answer `initialize` with `version`; everything else goes to the shared mock."""
    inner = planner.transport

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/mcp":
            body = json.loads(request.content)
            if body.get("method") == "initialize":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                    "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "graphban", "version": version}}})
        return inner.handle_request(request)

    transport = httpx.MockTransport(handler)
    for client in (planner, supervisor):
        client.close()
        client.transport = transport


def _until(git_repo, tmp_path, scripts, state, box: str):
    workspace = tmp_path / "ws"
    calls: list = []
    planner, supervisor = _clients(workspace, calls=calls)
    _serving(planner, supervisor, box)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
    )
    return result, calls


def test_until_refuses_an_older_box_naming_both_versions(git_repo, tmp_path, scripts, state):
    old = _older(RELEASED_WITH)
    result, calls = _until(git_repo, tmp_path, scripts, state, old)
    out = result.as_json()
    assert (out["ok"], out["reason"], out["exit"]) == (False, "config", 2), out
    assert old in result.detail and RELEASED_WITH in result.detail
    assert result.spawned == 0
    assert "register_agent" not in calls and "collision_clusters" not in calls, calls


@pytest.mark.parametrize("which", ["same", "newer"])
def test_until_runs_against_the_same_or_a_newer_box(git_repo, tmp_path, scripts, state, which):
    box = RELEASED_WITH if which == "same" else _newer(RELEASED_WITH)
    result, _ = _until(git_repo, tmp_path, scripts, state, box)
    assert result.reason == "idle", result.as_json()


# --- `gbfleet up` refuses before it does anything (GRPH-2527) ---------------------------


def _up(monkeypatch, tmp_path, git_repo, version: str):
    """Run `gbfleet up` against a box serving `version`; return (exit, stderr-capture, seen).

    The client is a real `Graphban` over a mock transport, so the CalVer is read off the
    wire by `server_compat.check` exactly as in production. `up` and the base resolution
    are stand-ins that only record that they were reached: a registered seat or a spawned
    child can only happen through them.
    """
    from gbfleet import cli
    from gbfleet.supervisor import Wave

    seen: dict = {"mcp": [], "up": 0, "spawned": 0, "base": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        seen["mcp"].append(body.get("params", {}).get("name") if method == "tools/call" else method)
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "graphban", "version": version}}})
        return httpx.Response(500, text="the test box answers only initialize")

    real = Graphban

    def client(*a, **kw):
        return real(*a, transport=httpx.MockTransport(handler), **kw)

    def spawn(*_a, **_k):
        seen["spawned"] += 1

    def fake_up(repo, seats, factory, client, **kw):
        seen["up"] += 1
        return Wave(reason="idle")

    def fake_base(*_a, **_k):
        seen["base"] += 1
        return None

    seats = tmp_path / "seats.txt"
    seats.write_text("WORKER-AAAAAA\n")
    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.setattr(cli, "Graphban", client)
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: spawn)
    monkeypatch.setattr(cli, "resolve_wave_base", fake_base)
    monkeypatch.setattr(cli, "up", fake_up)
    monkeypatch.setattr(cli, "report", lambda wave: None)
    code = cli.main(["up", "--repo", str(git_repo), "--server", "http://gb.invalid",
                     "--seats-file", str(seats), "--adapter", "gbagent"])
    return code, seen


def test_up_refuses_an_older_box_naming_both_versions(monkeypatch, tmp_path, git_repo, capsys):
    old = _older(RELEASED_WITH)
    code, seen = _up(monkeypatch, tmp_path, git_repo, old)
    err = capsys.readouterr().err
    assert code == 2, err
    assert err.startswith("gbfleet up: ") and old in err and RELEASED_WITH in err, err
    # Nothing past the handshake: no seat registered, no base asked for, no child spawned.
    assert seen["mcp"] == ["initialize"], seen
    assert (seen["up"], seen["base"], seen["spawned"]) == (0, 0, 0), seen


@pytest.mark.parametrize("which", ["same", "newer"])
def test_up_runs_against_the_same_or_a_newer_box(monkeypatch, tmp_path, git_repo, capsys, which):
    box = RELEASED_WITH if which == "same" else _newer(RELEASED_WITH)
    code, seen = _up(monkeypatch, tmp_path, git_repo, box)
    err = capsys.readouterr().err
    assert code == 0, err
    assert seen["up"] == 1 and seen["base"] == 1, seen
    assert "gbfleet up:" not in err, err
