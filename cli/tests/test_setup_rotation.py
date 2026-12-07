"""gban setup lists drains left on an old key and flags a differing env key (GRPH-2299)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gban import config, setup as setup_mod
from gban.doctor import PASS, UNKNOWN

OLD = "gb_sk_oldoldoldold1111"
NEW = "gb_sk_newnewnewnew2222"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("GBFLEET_API_KEY", raising=False)
    return tmp_path


def _drain(home: Path, name: str, key: str | None) -> None:
    units = home / ".config" / "systemd" / "user"
    units.mkdir(parents=True, exist_ok=True)
    (units / f"gbfleet-{name}.service").write_text("[Service]\n")
    if key is not None:
        env = home / ".config" / "gbfleet"
        env.mkdir(parents=True, exist_ok=True)
        (env / f"{name}.env").write_text(f"GBFLEET_API_KEY={key}\n")


def test_stale_drains_listed_with_reload_command(home):
    _drain(home, "a", OLD)
    _drain(home, "b", NEW)
    _drain(home, "c", None)
    lines = setup_mod.stale_drain_lines(NEW)
    assert all(l["name"] == "stale drain" and l["status"] == UNKNOWN for l in lines)
    text = " ".join(l["detail"] for l in lines)
    assert len(lines) == 2
    assert "gban fleet service install --name a" in text
    assert "gban fleet service install --name c" in text
    assert "--name b" not in text
    assert setup_mod.fingerprint(OLD) in text and setup_mod.fingerprint(NEW) in text
    assert OLD not in text and NEW not in text


def test_no_stale_drain_is_one_pass(home):
    _drain(home, "b", NEW)
    lines = setup_mod.stale_drain_lines(NEW)
    assert [(l["name"], l["status"]) for l in lines] == [("stale drain", PASS)]


def test_differing_env_key_is_unknown_and_never_prints_the_key(home, monkeypatch):
    monkeypatch.setenv("GBFLEET_API_KEY", OLD)
    lines = setup_mod.env_key_lines(NEW)
    assert [l["status"] for l in lines] == [UNKNOWN]
    blob = str(lines)
    assert setup_mod.fingerprint(OLD) in blob and setup_mod.fingerprint(NEW) in blob
    assert OLD not in blob and NEW not in blob


def test_empty_or_same_env_key_prints_nothing(home, monkeypatch):
    monkeypatch.setenv("GBFLEET_API_KEY", "")
    assert setup_mod.env_key_lines(NEW) == []
    monkeypatch.setenv("GBFLEET_API_KEY", NEW)
    assert setup_mod.env_key_lines(NEW) == []


def test_key_write_is_atomic_private_and_leaves_no_temp(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path / "gb"))
    config.save_supervisor_key("p", OLD)
    path = config.save_supervisor_key("p", NEW)
    assert config.is_private(path)
    assert config.stored_supervisor_key("p") == NEW
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def _borrower(home: Path, name: str, lender: str, kind: str = "systemd") -> None:
    """A unit installed with `--credential <lender>` (GRPH-2293): no env file of its own."""
    if kind == "launchd":
        import plistlib
        units = home / "Library" / "LaunchAgents"
        units.mkdir(parents=True, exist_ok=True)
        (units / f"dev.graphban.fleet.{name}.plist").write_bytes(plistlib.dumps(
            {"Label": name, "EnvironmentVariables": {"GBFLEET_SERVICE_CREDENTIAL": lender}}))
        return
    units = home / ".config" / "systemd" / "user"
    units.mkdir(parents=True, exist_ok=True)
    (units / f"gbfleet-{name}.service").write_text(
        f"# gbfleet-credential: {lender} — borrowed; uninstall never deletes x\n[Service]\n")


@pytest.mark.parametrize("kind", ["systemd", "launchd"])
def test_a_borrowing_drain_whose_lender_is_current_is_not_stale(home, kind):
    _drain(home, "lender", NEW)
    _borrower(home, "borrower", "lender", kind)
    lines = setup_mod.stale_drain_lines(NEW)
    assert [(l["name"], l["status"]) for l in lines] == [("stale drain", PASS)]


@pytest.mark.parametrize("kind", ["systemd", "launchd"])
def test_a_borrowing_drain_whose_lender_is_stale_names_the_lenders_reload(home, kind):
    _drain(home, "lender", OLD)
    _borrower(home, "borrower", "lender", kind)
    lines = setup_mod.stale_drain_lines(NEW)
    by_drain = {l["detail"].split()[0]: l["detail"] for l in lines}
    assert set(by_drain) == {"lender", "borrower"}
    assert all(l["status"] == UNKNOWN for l in lines)
    assert "borrows lender.env" in by_drain["borrower"]
    assert setup_mod.fingerprint(OLD) in by_drain["borrower"]
    assert "`gban fleet service install --name lender`" in by_drain["borrower"]
    assert "--name borrower" not in by_drain["borrower"]


def test_setup_run_never_writes_or_prints_the_env_key(tmp_path, home, monkeypatch, capsys):
    """Acceptance (D7): the whole setup output and every file it writes, grepped for the key.

    The only files allowed to hold a key are the 0600 key files; the env key is not the
    stored key here, so it must appear nowhere at all.
    """
    import test_setup as ts
    from gban import doctor as doctor_mod

    monkeypatch.setattr(doctor_mod, "find_supervisor", lambda: "")
    monkeypatch.setattr(doctor_mod, "offer_to_install", lambda *a, **k: False)
    monkeypatch.setattr(setup_mod, "grok_home", lambda: tmp_path / "grok" / "config.toml")
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
    env_key = "gb_sk_envenvenvenv9999"
    monkeypatch.setenv("GBFLEET_API_KEY", env_key)
    _drain(home, "a", OLD)

    repo, claude = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = ts.Server()
    monkeypatch.setattr(setup_mod.Client, "call", ts._context(server))
    lines, code, made = setup_mod.run(server, ts.URL, "core", repo, scope="user",
                                      install=False, home=claude)
    out = capsys.readouterr()
    stored = config.stored_supervisor_key("core")
    assert stored and stored != env_key

    statuses = {l["name"]: l["status"] for l in lines}
    assert statuses["env key"] == UNKNOWN
    assert statuses["stale drain"] == UNKNOWN
    blob = json.dumps(lines, ensure_ascii=False) + json.dumps(made, default=str) + out.out + out.err
    assert setup_mod.fingerprint(env_key) in blob and setup_mod.fingerprint(stored) in blob
    assert env_key not in blob
    for path in tmp_path.rglob("*"):
        if path.is_file() and path.name != f"a.env":
            assert env_key not in path.read_text(errors="replace"), path
