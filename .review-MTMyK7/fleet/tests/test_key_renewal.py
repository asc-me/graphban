"""GRPH-2721 (GRPH-P137 Idle expiry and renewal): a drain whose key idled out renews it from
this machine's gban session, writes it where the old one was and keeps running; a drain that
cannot renew stops with one line naming why and `gban login`."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import httpx
import pytest

from gbfleet import client as client_mod
from gbfleet import until
from gbfleet.client import Graphban, KeyDead, KeyIdled, ProtocolError
from gbfleet.supervisor import Limits

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

URL = "http://gb.invalid"
OLD = "gb_sk_" + "a" * 40
NEW = "gb_sk_" + "b" * 40
IDLE = {"detail": {"message": "api key idled out", "revoked_act": "idle", "hint": "renew"}}


def _refresh_token(sid: str) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"sid": sid}).encode()).decode().rstrip("=")
    return f"h.{claims}.s"


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(client_mod, "_renewed", {})
    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path / "gb"))
    (tmp_path / "gb").mkdir()
    for var in ("GBFLEET_SERVICE_NAME", "GBFLEET_SERVICE_CREDENTIAL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GBFLEET_API_KEY", OLD)
    return tmp_path / "gb"


def _session(home: Path, sid: str = "ses_abc") -> None:
    (home / "session.json").write_text(json.dumps({"refresh_token": _refresh_token(sid)}))


class Box:
    def __init__(self, *, refresh: int = 200, renew: int = 201, refusal: dict = IDLE):
        self.paths: list[str] = []
        self.refresh, self.renew, self.refusal = refresh, renew, refusal

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path == "/api/auth/refresh":
            if self.refresh != 200:
                return httpx.Response(self.refresh, json={"detail": "session revoked"})
            return httpx.Response(200, json={"access_token": "ACCESS"})
        if path == "/api/api-keys/renew":
            assert request.headers["authorization"] == "Bearer ACCESS"
            assert json.loads(request.content) == {"key": OLD}
            if self.renew != 201:
                return httpx.Response(self.renew, json={"detail": "this key was revoked by person"})
            return httpx.Response(201, json={"id": "k2", "plaintext": NEW})
        body = json.loads(request.content)
        if request.headers.get("x-api-key") != NEW:
            return httpx.Response(401, json=self.refusal)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "structuredContent": {"agents": []}}})


def _client(box: Box, **kw) -> Graphban:
    return Graphban(base_url=URL, api_key=OLD, transport=httpx.MockTransport(box),
                    renew_on_idle=True, **kw)


def test_an_idled_key_renews_writes_back_and_the_call_goes_through(fresh, monkeypatch):
    from gbfleet import service as service_mod

    _session(fresh)
    (fresh / "supervisor.json").write_text(json.dumps(
        {"keys": {"core": OLD, "other": "gb_sk_" + "c" * 40}, "projects": {}}))
    env_file = service_mod.env_path_for("drain")
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(f"GBFLEET_API_KEY={OLD}\n")
    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "drain")

    box = Box()
    c = _client(box)
    assert c.call("fleet_status") == {"agents": []}

    assert c.api_key == NEW
    assert box.paths == ["/api/mcp", "/api/auth/refresh", "/api/api-keys/renew", "/api/mcp"]
    assert client_mod.current_key(OLD) == NEW
    assert os.environ["GBFLEET_API_KEY"] == NEW
    assert env_file.read_text() == f"GBFLEET_API_KEY={NEW}\n"
    keys = json.loads((fresh / "supervisor.json").read_text())["keys"]
    assert keys == {"core": NEW, "other": "gb_sk_" + "c" * 40}


def test_a_second_holder_of_the_same_key_reuses_the_renewal(fresh):
    _session(fresh)
    box = Box()
    a, b = _client(box), _client(box)
    a.call("fleet_status")
    b.call("fleet_status")
    assert box.paths.count("/api/api-keys/renew") == 1
    assert b.api_key == NEW


def test_a_holder_that_did_not_opt_in_sees_the_old_failure(fresh):
    _session(fresh)
    box = Box()
    c = Graphban(base_url=URL, api_key=OLD, transport=httpx.MockTransport(box))
    with pytest.raises(ProtocolError) as exc:
        c.call("fleet_status")
    assert isinstance(exc.value, KeyIdled)
    assert box.paths == ["/api/mcp"]


def test_a_401_that_is_not_idle_is_not_renewed(fresh):
    _session(fresh)
    box = Box(refusal={"detail": "invalid api key"})
    with pytest.raises(ProtocolError) as exc:
        _client(box).call("fleet_status")
    assert not isinstance(exc.value, KeyIdled)
    assert box.paths == ["/api/mcp"]


def test_no_session_on_this_machine_is_one_line_naming_gban_login(fresh):
    box = Box()
    with pytest.raises(KeyDead) as exc:
        _client(box).call("fleet_status")
    line = str(exc.value)
    assert "\n" not in line and "no gban session" in line
    assert line.endswith("run `gban login` on this machine")
    assert box.paths == ["/api/mcp"]


def test_a_signed_out_session_names_the_session_and_does_not_retry(fresh):
    _session(fresh, "ses_gone")
    box = Box(refresh=401)
    with pytest.raises(KeyDead) as exc:
        _client(box).call("fleet_status")
    line = str(exc.value)
    assert "ses_gone" in line and "signed out" in line and "`gban login`" in line
    assert box.paths == ["/api/mcp", "/api/auth/refresh"]
    assert os.environ["GBFLEET_API_KEY"] == OLD


def test_a_refused_renewal_is_a_dead_key(fresh):
    _session(fresh)
    box = Box(renew=409)
    with pytest.raises(KeyDead) as exc:
        _client(box).call("fleet_status")
    assert "revoked by person" in str(exc.value)
    assert box.paths.count("/api/mcp") == 1


def test_until_stops_on_a_dead_key_with_one_line(git_repo: Path, tmp_path: Path, scripts,
                                                  state: Path, monkeypatch):
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace)
    line = "gbfleet: the agent key idled out and this machine has no gban session to renew " \
           "it from; run `gban login` on this machine"

    def dead(tool, **arguments):
        raise KeyDead(line)

    monkeypatch.setattr(supervisor, "call", dead)
    monkeypatch.setattr(supervisor, "fleet_status", lambda **a: dead("fleet_status", **a))
    monkeypatch.setattr(planner, "call", dead)

    result = until.run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server=URL, adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=2),
    )
    assert result.reason == "key_dead"
    assert result.exit == until.EXIT_KEY_DEAD
    assert result.detail == line
    assert planner.renew_on_idle and supervisor.renew_on_idle
