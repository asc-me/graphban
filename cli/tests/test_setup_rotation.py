"""gban setup lists drains left on an old key and flags a differing env key (GRPH-2299)."""
from __future__ import annotations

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
