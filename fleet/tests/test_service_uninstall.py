"""GRPH-2697: `gbfleet service uninstall` revokes the key minted for the service.

It used to delete `<name>.env` and never ask the server, so every uninstalled drain left a
credential with no expiry that anyone holding a copy could still use. Nothing here reaches a
real server or scheduler: `drain.open_ledger` is replaced by a fake key registry and
`service._run` by the fake supervisor `test_service` installs with.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gbfleet import client as client_mod  # noqa: E402
from gbfleet import drain, service  # noqa: E402
from gbfleet.cli import main  # noqa: E402

from test_service import KEY, _lender, _plan, _quiet_install  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="launchd / systemd units")

KINDS = ["launchd", "systemd"]
PREFIX = KEY[:12]


class FakeKeys:
    """The person's key registry as the session sees it: ids, prefixes, revoked flags."""

    def __init__(self, *, unreachable: bool = False, revoke_fails: bool = False) -> None:
        self.rows: dict[str, dict] = {}
        self.revoked: list[str] = []
        self.opened: list[str] = []
        self.unreachable = unreachable
        self.revoke_fails = revoke_fails

    def add(self, key_id: str, prefix: str) -> None:
        self.rows[key_id] = {"id": key_id, "name": f"{key_id}@host", "prefix": prefix,
                             "revoked": False}

    def open(self, server: str) -> "FakeKeys":
        self.opened.append(server)
        if self.unreachable:
            raise client_mod.ServerUnreachable(f"could not reach {server}: refused")
        return self

    def list_keys(self) -> list[dict]:
        return [dict(row) for row in self.rows.values()]

    def revoke_key(self, key_id: str) -> None:
        if self.revoke_fails:
            raise client_mod.ServerUnreachable("connection reset")
        self.rows[key_id]["revoked"] = True
        self.revoked.append(key_id)


def _installed(monkeypatch, git_repo: Path, kind: str, name: str, *, key_id: str = "",
               credential: str | None = None) -> Path:
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    _quiet_install(monkeypatch, kind, name)
    plan = _plan(git_repo, name=name, kind=kind, credential=credential)
    service.install(plan, "" if credential else KEY)
    if key_id:
        drain._record_key_id(name, key_id)
    return service.unit_path_for(name, kind)


def _server(monkeypatch, keys: FakeKeys) -> FakeKeys:
    monkeypatch.setattr(drain, "open_ledger", keys.open)
    return keys


@pytest.mark.parametrize("kind", KINDS)
def test_uninstall_revokes_the_key_it_minted_then_removes_the_file(
        git_repo: Path, monkeypatch, capsys, kind):
    """Sabotage: skip the `ledger.revoke_key` call in `service._revoke_recorded` (return "")
    and `keys.revoked` stays empty, so this test fails."""
    name = "GRPH-P7"
    unit = _installed(monkeypatch, git_repo, kind, name, key_id="key_07")
    keys = _server(monkeypatch, FakeKeys())
    keys.add("key_07", PREFIX)
    keys.add("key_99", "gbk_other")
    env = service.env_path_for(name)
    assert env.exists()

    code = main(["service", "uninstall", "--name", name])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert keys.revoked == ["key_07"], "uninstall did not revoke the key it minted"
    assert keys.opened == ["http://gb.invalid"], "revoke asked another server than the unit's"
    assert not env.exists() and not unit.exists()
    assert not drain.key_id_path(name).exists()
    assert f"key: revoked key_07, prefix {PREFIX}" in out.out
    assert KEY not in out.out + out.err


@pytest.mark.parametrize("kind", KINDS)
def test_a_borrowed_key_is_neither_revoked_nor_removed(git_repo: Path, monkeypatch, capsys,
                                                       kind):
    lender = _lender("drain")
    drain._record_key_id("drain", "key_01")
    unit = _installed(monkeypatch, git_repo, kind, "GRPH-P1", credential="drain")
    keys = _server(monkeypatch, FakeKeys())
    keys.add("key_01", PREFIX)

    code = main(["service", "uninstall", "--name", "GRPH-P1"])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert keys.revoked == [] and keys.opened == []
    assert not unit.exists()
    assert lender.exists(), "uninstalling the borrower deleted the lender's key file"
    assert drain.key_id_path("drain").exists()
    assert "borrowed from 'drain'" in out.out


@pytest.mark.parametrize("kind", KINDS)
def test_an_unreachable_server_says_the_key_is_live_and_exits_non_zero(
        git_repo: Path, monkeypatch, capsys, kind):
    name = "GRPH-P8"
    unit = _installed(monkeypatch, git_repo, kind, name, key_id="key_08")
    keys = _server(monkeypatch, FakeKeys(unreachable=True))
    keys.add("key_08", PREFIX)
    env = service.env_path_for(name)

    code = main(["service", "uninstall", "--name", name])
    out = capsys.readouterr()
    assert code == 1
    assert "key key_08 was NOT revoked and is still LIVE" in out.err
    assert "Settings > API keys" in out.err
    assert f"gbfleet service uninstall --name {name}" in out.err
    assert keys.revoked == []
    assert not unit.exists(), "the unit should still be stopped and removed"
    # Revoke, then delete: the file and its record stay while the key is live.
    assert env.exists() and drain.key_id_path(name).exists()
    assert KEY not in out.out + out.err


@pytest.mark.parametrize("kind", KINDS)
def test_a_failed_revoke_keeps_the_file_and_a_rerun_revokes_it(git_repo: Path, monkeypatch,
                                                               capsys, kind):
    name = "GRPH-P9"
    unit = _installed(monkeypatch, git_repo, kind, name, key_id="key_09")
    # The default login is another server than the unit's `--server` (GRPH-2800).
    monkeypatch.setattr(client_mod, "gban_url", lambda: "http://default.invalid")
    keys = _server(monkeypatch, FakeKeys(revoke_fails=True))
    keys.add("key_09", PREFIX)
    env = service.env_path_for(name)
    assert main(["service", "uninstall", "--name", name]) == 1
    assert env.exists() and not unit.exists()
    capsys.readouterr()

    keys.revoke_fails = False
    assert main(["service", "uninstall", "--name", name]) == 0
    assert keys.revoked == ["key_09"]
    assert keys.opened == ["http://gb.invalid"] * 2, "the retry asked another server"
    assert not env.exists() and not drain.key_id_path(name).exists()
    assert not service.revoke_server_path(name).exists()


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_with_no_record_of_the_server_asks_none(git_repo: Path, monkeypatch, capsys,
                                                        kind):
    """A key file kept by an earlier version has no unit and no saved server (GRPH-2800)."""
    name = "GRPH-PY"
    unit = _installed(monkeypatch, git_repo, kind, name, key_id="key_10")
    monkeypatch.setattr(client_mod, "gban_url", lambda: "http://default.invalid")
    keys = _server(monkeypatch, FakeKeys())
    keys.add("key_10", PREFIX)
    env = service.env_path_for(name)
    unit.unlink()

    assert main(["service", "uninstall", "--name", name]) == 1
    err = capsys.readouterr().err
    assert keys.opened == [], "a server was guessed"
    assert "still LIVE" in err and "which server" in err
    assert env.exists() and drain.key_id_path(name).exists()


@pytest.mark.parametrize("kind", KINDS)
def test_a_key_with_no_record_is_yours_and_never_revoked(git_repo: Path, monkeypatch, capsys,
                                                         kind):
    """A unit installed from `$GBFLEET_API_KEY` holds the person's own key: no server call."""
    name = "GRPH-PX"
    unit = _installed(monkeypatch, git_repo, kind, name)
    keys = _server(monkeypatch, FakeKeys())
    env = service.env_path_for(name)

    code = main(["service", "uninstall", "--name", name])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert keys.opened == [] and keys.revoked == []
    assert not unit.exists() and not env.exists()
    assert "key: not revoked" in out.out


@pytest.mark.parametrize("kind", KINDS)
def test_a_key_another_service_holds_is_not_revoked(git_repo: Path, monkeypatch, capsys,
                                                    kind):
    _lender("drain")  # the same KEY, copied into another installed service's file
    monkeypatch.setattr(service, "installed_names", lambda kind="": ["drain", "GRPH-P5"])
    name = "GRPH-P5"
    _installed(monkeypatch, git_repo, kind, name, key_id="key_05")
    keys = _server(monkeypatch, FakeKeys())
    keys.add("key_05", PREFIX)

    code = main(["service", "uninstall", "--name", name])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert keys.revoked == []
    assert "NOT revoked" in out.out and "drain" in out.out
