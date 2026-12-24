"""GRPH-2722: `gban` adopts a `supervisor.json` key minted before owners, in place.

The successor is written into the key file only after its first successful call; a failed
call keeps the old key, records why on the box, and a later run tries again.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gban import client as client_mod
from gban import config, setup as setup_mod
from gban.cli import main

OLD = "gb_sk_old0000000000000000000000000000000000"
NEW = "gb_sk_new0000000000000000000000000000000000"
URL = "http://gb.invalid"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    # No installed drains under a real home. `Path.home()` reads USERPROFILE on Windows, not
    # HOME, so the home itself is pinned rather than one platform's variable for it.
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    config.save_settings(url=URL)
    config.save_session("RT")
    config.save_supervisor_key("core", OLD)
    return tmp_path


class Box:
    """A fake server: records each call as (method, path, credential, body)."""

    def __init__(self, *, adopt=(200, None), confirm=(200, {"id": "k2", "adopted": "k1"}),
                 owned=False):
        self.calls: list[tuple] = []
        self.adopt = adopt
        self.confirm = confirm
        self.owned = owned

    def __call__(self, client, method, path, body, headers, timeout=None):
        cred = headers.get("Authorization") or headers.get("X-API-Key") or ""
        self.calls.append((method, path, cred, body))
        if path == "/api/auth/refresh":
            return 200, {"access_token": "AT"}
        if method == "GET" and path == "/api/api-keys":
            return 200, [{"prefix": OLD[:10], "unowned": not self.owned, "revoked": False}]
        if path == "/api/api-keys/adopt":
            status, payload = self.adopt
            return status, payload or {"state": "minted", "id": "k2", "adopts_key_id": "k1",
                                       "plaintext": NEW}
        if path == "/api/api-keys/adopt/confirm":
            # The file must still hold the old key when the first call is made.
            assert config.stored_supervisor_key("core") == OLD
            return self.confirm
        if path == "/api/api-keys/adopt/failed":
            return 200, {"id": "k1"}
        return 200, {}

    def paths(self):
        return [c[1] for c in self.calls]


def _box(monkeypatch, **kw) -> Box:
    box = Box(**kw)
    monkeypatch.setattr(client_mod.Client, "_open",
                        lambda self, method, path, body, headers, timeout=None:
                        box(self, method, path, body, headers, timeout))
    return box


def test_adopts_and_writes_the_new_key_only_after_its_first_call(home, monkeypatch):
    box = _box(monkeypatch)
    lines = setup_mod.adopt_stored_keys(URL)
    assert box.paths() == ["/api/auth/refresh", "/api/api-keys/adopt",
                           "/api/api-keys/adopt/confirm"]
    assert box.calls[1][3] == {"key": OLD}
    assert box.calls[2][2] == NEW
    assert config.stored_supervisor_key("core") == NEW
    assert config.key_settled(NEW)
    assert any("adopted the core key" in line for line in lines)
    # Settled: the next run asks nothing.
    box.calls.clear()
    assert setup_mod.adopt_stored_keys(URL) == []
    assert box.calls == []


def test_a_failed_first_call_keeps_the_old_key_and_reports(home, monkeypatch):
    box = _box(monkeypatch, confirm=(503, {"detail": "down"}))
    lines = setup_mod.adopt_stored_keys(URL, now=100_000.0)
    assert config.stored_supervisor_key("core") == OLD
    failed = [c for c in box.calls if c[1] == "/api/api-keys/adopt/failed"]
    assert failed and failed[0][3]["key"] == OLD and "down" in failed[0][3]["error"]
    assert any("adoption failed" in line for line in lines)
    # Not on every keystroke ...
    box.calls.clear()
    assert setup_mod.adopt_stored_keys(URL, now=100_000.0 + 60) == []
    assert box.calls == []
    # ... but a later run tries again.
    box.confirm = (200, {"id": "k3", "adopted": "k1"})
    setup_mod.adopt_stored_keys(URL, now=100_000.0 + setup_mod.ADOPTION_RETRY_S)
    assert config.stored_supervisor_key("core") == NEW


def test_an_unwritable_key_file_mints_nothing(home, monkeypatch):
    """GRPH-2812: the old key outlives the swap, so a swap that can never be saved would
    otherwise mint another successor on every command."""
    box = _box(monkeypatch)

    def refuse(path, blob):
        raise OSError("read-only file system")

    monkeypatch.setattr(config, "_write", refuse)
    with pytest.raises(OSError):
        setup_mod.adopt_stored_keys(URL)
    assert "/api/api-keys/adopt" not in box.paths()


def test_a_new_key_that_cannot_be_saved_keeps_the_old_and_waits(home, monkeypatch):
    box = _box(monkeypatch)

    def refuse(project, old, new):
        raise OSError("disk full")

    monkeypatch.setattr(config, "replace_supervisor_key", refuse)
    lines = setup_mod.adopt_stored_keys(URL, now=100_000.0)
    assert config.stored_supervisor_key("core") == OLD
    assert any("disk full" in line and "old key stays in use" in line for line in lines)
    box.calls.clear()
    assert setup_mod.adopt_stored_keys(URL, now=100_000.0 + 60) == []
    assert box.calls == []


def test_an_owned_key_is_settled_without_a_swap(home, monkeypatch):
    box = _box(monkeypatch, adopt=(200, {"state": "owned", "id": "k1"}))
    assert setup_mod.adopt_stored_keys(URL) == []
    assert config.stored_supervisor_key("core") == OLD
    assert config.key_settled(OLD)
    assert "/api/api-keys/adopt/confirm" not in box.paths()


def test_no_session_tries_nothing(home, monkeypatch):
    config.clear_session()
    box = _box(monkeypatch)
    assert setup_mod.adopt_stored_keys(URL) == []
    assert box.calls == []


def test_a_key_with_another_copy_on_the_machine_is_not_swapped(home, monkeypatch):
    box = _box(monkeypatch)
    drains = home / ".config" / "gbfleet"
    drains.mkdir(parents=True)
    (drains / "grph-p1.env").write_text(f"GBFLEET_API_KEY={OLD}\n")
    monkeypatch.setattr(setup_mod, "_installed_drains", lambda: {"grph-p1": drains / "u"})
    lines = setup_mod.adopt_stored_keys(URL)
    assert config.stored_supervisor_key("core") == OLD
    assert "/api/api-keys/adopt" not in box.paths(), "minted a successor before checking copies"
    assert "/api/api-keys/adopt/confirm" not in box.paths()
    failed = [c for c in box.calls if c[1] == "/api/api-keys/adopt/failed"]
    assert "drain grph-p1" in failed[0][3]["error"]
    assert any("gban setup" in line for line in lines)


def test_an_owned_key_with_another_copy_is_settled_without_a_mint(home, monkeypatch):
    """Copies of a key that already has an owner are not an adoption failure."""
    box = _box(monkeypatch, owned=True)
    drains = home / ".config" / "gbfleet"
    drains.mkdir(parents=True)
    (drains / "grph-p1.env").write_text(f"GBFLEET_API_KEY={OLD}\n")
    monkeypatch.setattr(setup_mod, "_installed_drains", lambda: {"grph-p1": drains / "u"})
    assert setup_mod.adopt_stored_keys(URL) == []
    assert config.stored_supervisor_key("core") == OLD
    assert config.key_settled(OLD)
    assert "/api/api-keys/adopt" not in box.paths()
    assert "/api/api-keys/adopt/failed" not in box.paths()


def test_every_gban_command_rides_adoption_but_login_does_not(home, monkeypatch):
    box = _box(monkeypatch)
    monkeypatch.setattr("gban.cli._poll", lambda args: None)
    monkeypatch.setattr("gban.cli.COMMANDS", {**__import__("gban.cli").cli.COMMANDS,
                                              "whoami": lambda args: 0,
                                              "login": lambda args: 0})
    main(["login", "--email", "a@b.c"])
    assert box.calls == []
    main(["whoami"])
    assert "/api/api-keys/adopt/confirm" in box.paths()
    assert config.stored_supervisor_key("core") == NEW
