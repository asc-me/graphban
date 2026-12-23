"""GRPH-2721 (GRPH-P137 Idle expiry and renewal): `gban` renews an idled-out agent key from
this machine's session, writes it where the old one was, and keeps going — or stops with one
line naming why and `gban login`."""
from __future__ import annotations

import base64
import json

import pytest

from gban import client as client_mod
from gban import config
from gban.client import Client, KeyDead, Refused

URL = "http://gb.invalid"
OLD = "gb_sk_" + "a" * 40
NEW = "gb_sk_" + "b" * 40
IDLE = {"detail": {"message": "api key idled out", "revoked_act": "idle", "hint": "renew"}}


def _refresh_token(sid: str) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"sid": sid}).encode()).decode().rstrip("=")
    return f"h.{claims}.s"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.delenv(config.API_KEY_ENV, raising=False)
    return tmp_path


class FakeBox:
    """The three routes renewal touches, recording every request."""

    def __init__(self, *, refresh_status: int = 200, renew_status: int = 201,
                 refusal: dict | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.refresh_status = refresh_status
        self.renew_status = renew_status
        self.refusal = refusal if refusal is not None else IDLE
        self.live = {NEW}

    def __call__(self, client, method, path, body, headers, timeout=None):
        self.calls.append((path, dict(headers)))
        if path == "/api/auth/refresh":
            if self.refresh_status != 200:
                return self.refresh_status, {"detail": "session revoked"}
            return 200, {"access_token": "ACCESS"}
        if path == "/api/api-keys/renew":
            assert headers.get("Authorization") == "Bearer ACCESS"
            assert body == {"key": OLD}
            if self.renew_status != 201:
                return self.renew_status, {"detail": "this key was revoked by person"}
            return 201, {"id": "k2", "plaintext": NEW}
        if headers.get("X-API-Key") in self.live:
            return 200, {"ok": True}
        return 401, self.refusal


def _install(monkeypatch, box: FakeBox) -> FakeBox:
    monkeypatch.setattr(Client, "_open", lambda self, m, p, b, h, t=None: box(self, m, p, b, h, t))
    return box


def test_an_idled_key_is_renewed_written_back_and_the_call_goes_through(home, monkeypatch):
    box = _install(monkeypatch, FakeBox())
    config.save_session(_refresh_token("ses_abc"))
    config.save_supervisor_key("core", OLD)
    config.save_supervisor_key("other", "gb_sk_" + "c" * 40)

    c = Client(URL, api_key=OLD)
    assert c.call("POST", "/api/mcp", {}) == {"ok": True}

    assert c.api_key == NEW
    assert config.stored_supervisor_key("core") == NEW
    assert config.stored_supervisor_key("other") == "gb_sk_" + "c" * 40
    assert [p for p, _h in box.calls] == [
        "/api/mcp", "/api/auth/refresh", "/api/api-keys/renew", "/api/mcp"]
    assert config.is_private(home / config.SUPERVISOR_KEYS_FILE)


def test_a_key_refused_for_another_reason_is_not_renewed(home, monkeypatch):
    box = _install(monkeypatch, FakeBox(refusal={"detail": "invalid api key"}))
    config.save_session(_refresh_token("ses_abc"))
    with pytest.raises(Refused) as exc:
        Client(URL, api_key=OLD).call("POST", "/api/mcp", {})
    assert exc.value.status == 401
    assert [p for p, _h in box.calls] == ["/api/mcp"]


def test_no_session_on_this_machine_stops_with_one_line_naming_gban_login(home, monkeypatch):
    _install(monkeypatch, FakeBox())
    with pytest.raises(KeyDead) as exc:
        Client(URL, api_key=OLD).call("POST", "/api/mcp", {})
    advice = exc.value.advice("gban")
    assert "\n" not in advice
    assert "no gban session" in advice
    assert advice.endswith("run `gban login` on this machine")


def test_a_signed_out_session_stops_naming_the_session(home, monkeypatch):
    box = _install(monkeypatch, FakeBox(refresh_status=401))
    config.save_session(_refresh_token("ses_gone"))
    config.save_supervisor_key("core", OLD)
    with pytest.raises(KeyDead) as exc:
        Client(URL, api_key=OLD).call("POST", "/api/mcp", {})
    advice = exc.value.advice("gban")
    assert "ses_gone" in advice and "signed out" in advice
    assert "`gban login`" in advice and "\n" not in advice
    # Nothing was minted, nothing rewritten, and the dead key was not retried.
    assert config.stored_supervisor_key("core") == OLD
    assert [p for p, _h in box.calls] == ["/api/mcp", "/api/auth/refresh"]


def test_a_refused_renewal_stops_instead_of_retrying(home, monkeypatch):
    box = _install(monkeypatch, FakeBox(renew_status=409))
    config.save_session(_refresh_token("ses_abc"))
    with pytest.raises(KeyDead) as exc:
        Client(URL, api_key=OLD).call("POST", "/api/mcp", {})
    assert "revoked by person" in exc.value.why
    assert [p for p, _h in box.calls].count("/api/mcp") == 1


def test_main_prints_the_one_line_and_exits_no_session(home, monkeypatch, capsys):
    from gban.cli import main

    _install(monkeypatch, FakeBox())

    def verb(_args):
        Client(URL, api_key=OLD).call("POST", "/api/mcp", {})
        return 0

    monkeypatch.setitem(__import__("gban.cli", fromlist=["COMMANDS"]).COMMANDS, "doctor", verb)
    assert main(["--server", URL, "doctor"]) == client_mod.EXIT_NO_SESSION
    err = [line for line in capsys.readouterr().err.splitlines() if "login" in line]
    assert err == ["gban: the agent key idled out and this machine has no gban session to "
                   "renew it from; run `gban login` on this machine"]


def test_replace_agent_key_leaves_an_unstored_key_alone(home):
    config.save_supervisor_key("core", OLD)
    assert config.replace_agent_key("gb_sk_" + "d" * 40, NEW) == []
    assert config.stored_supervisor_key("core") == OLD
    assert config.replace_agent_key(OLD, "not-a-key") == []
    assert config.replace_agent_key(OLD, NEW) == ["core"]
