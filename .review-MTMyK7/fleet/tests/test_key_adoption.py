"""GRPH-2722: gbfleet adopts a key minted before owners, in place.

The successor is written into the key file only after its first successful call; a failed
call keeps the old key, tells the server why, and leaves the next run to try again.
"""
import json
from types import SimpleNamespace

import httpx

from gbfleet import cli as cli_mod
from gbfleet import client as client_mod
from gbfleet import service as service_mod

OLD = "gb_sk_old0000000000000000000000000000000000"
NEW = "gb_sk_new0000000000000000000000000000000000"


def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path / "gb"))
    (tmp_path / "gb").mkdir()
    (tmp_path / "gb" / "session.json").write_text(json.dumps({"refresh_token": "rt"}))
    # Path.home() reads USERPROFILE on Windows, not HOME, so the home itself is pinned.
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)


def _server(seen, *, adopt=None, confirm=200):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.url.path, request.headers.get("x-api-key", ""), body))
        if request.url.path == "/api/auth/refresh":
            return httpx.Response(200, json={"access_token": "at"})
        if request.url.path == "/api/api-keys/adopt":
            return adopt or httpx.Response(
                200, json={"state": "minted", "id": "k2", "adopts_key_id": "k1",
                           "plaintext": NEW})
        if request.url.path == "/api/api-keys/adopt/confirm":
            return httpx.Response(confirm, json={"id": "k2", "adopted": "k1"})
        if request.url.path == "/api/api-keys/adopt/failed":
            return httpx.Response(200, json={"id": "k1"})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def test_adopts_and_writes_only_after_the_first_call(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    seen, written = [], []

    def write(key):
        # The first call has already been made when the file is written.
        assert any(path == "/api/api-keys/adopt/confirm" for path, *_ in seen)
        written.append(key)

    out = client_mod.adopt_in_place("http://box", OLD, write, transport=_server(seen))
    assert out.state == "adopted" and out.key == NEW
    assert written == [NEW]
    paths = [p for p, *_ in seen]
    assert paths == ["/api/auth/refresh", "/api/api-keys/adopt", "/api/api-keys/adopt/confirm"]
    assert seen[1][2] == {"key": OLD}
    assert seen[2][1] == NEW  # the confirm is made WITH the successor


def test_a_failed_first_call_keeps_the_old_key_and_reports(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    seen, written = [], []
    out = client_mod.adopt_in_place("http://box", OLD, written.append,
                                    transport=_server(seen, confirm=503))
    assert out.state == "failed" and out.key == OLD
    assert written == []
    failed = [b for p, _k, b in seen if p == "/api/api-keys/adopt/failed"]
    assert failed and failed[0]["key"] == OLD and "503" in failed[0]["error"]


def test_an_owned_key_is_left_alone(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    seen, written = [], []
    owned = httpx.Response(200, json={"state": "owned", "id": "k1"})
    out = client_mod.adopt_in_place("http://box", OLD, written.append,
                                    transport=_server(seen, adopt=owned))
    assert out.state == "owned" and out.key == OLD and written == []


def test_no_session_tries_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path))

    def boom(request):  # pragma: no cover - must not run
        raise AssertionError("no network without a session")

    out = client_mod.adopt_in_place("http://box", OLD, lambda k: None,
                                    transport=httpx.MockTransport(boom))
    assert out.state == "skipped" and out.key == OLD


def test_an_unwritable_key_file_still_runs_on_the_new_key(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)

    def write(key):
        raise OSError("read-only file system")

    out = client_mod.adopt_in_place("http://box", OLD, write, transport=_server([]))
    assert out.state == "unsaved" and out.key == NEW
    assert "gban setup" in out.detail
    assert "revoked" not in out.detail  # the file's old key still works (GRPH-2812)


def test_until_start_adopts_the_services_env_file_key(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(service_mod, "env_path_for", lambda n: tmp_path / "cfg" / f"{n}.env")
    env = tmp_path / "cfg" / "drain-a.env"
    env.parent.mkdir()
    env.write_text(f"GBFLEET_API_KEY={OLD}\n")
    monkeypatch.setenv(service_mod.SERVICE_NAME_ENV, "drain-a")
    monkeypatch.setenv(cli_mod.API_KEY_ENV, OLD)
    monkeypatch.setattr(service_mod, "host", lambda: SimpleNamespace(kind=""))
    seen = []
    real = client_mod.adopt_in_place
    monkeypatch.setattr(client_mod, "adopt_in_place",
                        lambda *a, **k: real(*a, transport=_server(seen), **k))

    key = cli_mod._adopt_service_key(SimpleNamespace(server="http://box"), OLD)
    assert key == NEW
    assert env.read_text() == f"GBFLEET_API_KEY={NEW}\n"
    import os
    assert os.environ[cli_mod.API_KEY_ENV] == NEW
    # The new key is settled: the next start asks nothing.
    seen.clear()
    assert cli_mod._adopt_service_key(SimpleNamespace(server="http://box"), NEW) == NEW
    assert seen == []


def test_until_start_leaves_a_hand_exported_key_alone(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(service_mod, "env_path_for", lambda n: tmp_path / "cfg" / f"{n}.env")
    env = tmp_path / "cfg" / "drain-a.env"
    env.parent.mkdir()
    env.write_text(f"GBFLEET_API_KEY={NEW}\n")  # the file holds a different key
    monkeypatch.setenv(service_mod.SERVICE_NAME_ENV, "drain-a")
    monkeypatch.setattr(service_mod, "host", lambda: SimpleNamespace(kind=""))

    def boom(*a, **k):  # pragma: no cover - must not run
        raise AssertionError("the file does not hold this key; nothing to adopt")

    monkeypatch.setattr(client_mod, "adopt_in_place", boom)
    assert cli_mod._adopt_service_key(SimpleNamespace(server="http://box"), OLD) == OLD
    assert env.read_text() == f"GBFLEET_API_KEY={NEW}\n"


def test_until_start_does_not_swap_a_key_copied_elsewhere(tmp_path, monkeypatch):
    """The drain env key is normally the same key supervisor.json and sibling drains hold.
    Swapping only this env file would leave those callers on a superseded key."""
    _home(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(service_mod, "env_path_for", lambda n: tmp_path / "cfg" / f"{n}.env")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    env = cfg / "drain-a.env"
    env.write_text(f"GBFLEET_API_KEY={OLD}\n")
    (cfg / "drain-b.env").write_text(f"GBFLEET_API_KEY={OLD}\n")
    (tmp_path / "gb" / "supervisor.json").write_text(
        json.dumps({"keys": {"core": OLD}}))
    monkeypatch.setenv(service_mod.SERVICE_NAME_ENV, "drain-a")
    monkeypatch.setenv(cli_mod.API_KEY_ENV, OLD)
    monkeypatch.setattr(service_mod, "host", lambda: SimpleNamespace(kind=""))
    seen = []
    real = client_mod.adopt_in_place
    monkeypatch.setattr(client_mod, "adopt_in_place",
                        lambda *a, **k: real(*a, transport=_server(seen), **k))
    opened = []
    real_open = client_mod.LedgerSession.open

    def open_session(base_url, *, transport=None):
        opened.append(base_url)
        return real_open(base_url, transport=_server(seen))

    monkeypatch.setattr(client_mod.LedgerSession, "open", open_session)

    key = cli_mod._adopt_service_key(
        SimpleNamespace(server="http://box", repo=str(tmp_path / "repo")), OLD)
    assert key == OLD
    assert env.read_text() == f"GBFLEET_API_KEY={OLD}\n"
    assert (cfg / "drain-b.env").read_text() == f"GBFLEET_API_KEY={OLD}\n"
    paths = [p for p, *_ in seen]
    assert "/api/api-keys/adopt" not in paths
    assert "/api/api-keys/adopt/confirm" not in paths
    failed = [b for p, _k, b in seen if p == "/api/api-keys/adopt/failed"]
    assert failed and failed[0]["key"] == OLD
    assert "supervisor.json" in failed[0]["error"]
    assert "drain drain-b" in failed[0]["error"]
