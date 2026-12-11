"""gban setup lists drains left on an old key and flags a differing env key (GRPH-2299)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gban import config, setup as setup_mod
from gban.doctor import PASS, UNKNOWN

OLD = "gb_sk_oldoldoldold1111"
NEW = "gb_sk_newnewnewnew2222"
OTHER = "gb_sk_otherotherother33"
PROJECT = "agentledger"


def _exec(project: str | None) -> str:
    """The `until` invocation gbfleet writes into a unit, naming `project` when given."""
    named = f" --project {project}" if project else ""
    return f"/usr/local/bin/gbfleet until --repo /src/r --server http://gb{named} --interval 60"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("GBFLEET_API_KEY", raising=False)
    return tmp_path


def _drain(home: Path, name: str, key: str | None, project: str | None = PROJECT) -> None:
    units = home / ".config" / "systemd" / "user"
    units.mkdir(parents=True, exist_ok=True)
    (units / f"gbfleet-{name}.service").write_text(f"[Service]\nExecStart={_exec(project)}\n")
    if key is not None:
        env = home / ".config" / "gbfleet"
        env.mkdir(parents=True, exist_ok=True)
        (env / f"{name}.env").write_text(f"GBFLEET_API_KEY={key}\n")


def test_stale_drains_listed_with_reload_command(home):
    _drain(home, "a", OLD)
    _drain(home, "b", NEW)
    _drain(home, "c", None)
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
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
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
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


def _launchd_drain(home: Path, name: str, project: str | None, lender: str = "") -> None:
    import plistlib
    units = home / "Library" / "LaunchAgents"
    units.mkdir(parents=True, exist_ok=True)
    env = home / ".config" / "gbfleet" / f"{lender or name}.env"
    job = {"Label": name, "ProgramArguments": [
        "/bin/sh", "-c", f"set -a; . {env}; set +a; exec {_exec(project)}"]}
    if lender:
        job["EnvironmentVariables"] = {"GBFLEET_SERVICE_CREDENTIAL": lender}
    (units / f"dev.graphban.fleet.{name}.plist").write_bytes(plistlib.dumps(job))


def _borrower(home: Path, name: str, lender: str, kind: str = "systemd") -> None:
    """A unit installed with `--credential <lender>` (GRPH-2293): no env file of its own."""
    if kind == "launchd":
        _launchd_drain(home, name, PROJECT, lender)
        return
    units = home / ".config" / "systemd" / "user"
    units.mkdir(parents=True, exist_ok=True)
    (units / f"gbfleet-{name}.service").write_text(
        f"# gbfleet-credential: {lender} — borrowed; uninstall never deletes x\n"
        f"[Service]\nExecStart={_exec(PROJECT)}\n", encoding="utf-8")


@pytest.mark.parametrize("kind", ["systemd", "launchd"])
def test_only_drains_for_the_project_being_set_up_are_listed(home, kind):
    """GRPH-2316: another project's drain runs on its own key and is never this one's stale."""
    if kind == "launchd":
        _launchd_drain(home, "mine", PROJECT)
        _launchd_drain(home, "theirs", "super-arc")
        env = home / ".config" / "gbfleet"
        env.mkdir(parents=True, exist_ok=True)
        (env / "mine.env").write_text(f"GBFLEET_API_KEY={OLD}\n")
        (env / "theirs.env").write_text(f"GBFLEET_API_KEY={OTHER}\n")
    else:
        _drain(home, "mine", OLD, PROJECT)
        _drain(home, "theirs", OTHER, "super-arc")
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
    assert [l["status"] for l in lines] == [UNKNOWN]
    assert lines[0]["detail"].startswith("mine ")
    assert "theirs" not in str(lines)


def test_other_projects_drains_on_other_keys_still_pass(home):
    _drain(home, "mine", NEW, PROJECT)
    _drain(home, "gbc", OTHER, "graphban-control")
    _drain(home, "sa", OLD, "super-arc")
    _drain(home, "eq", OTHER, f"{PROJECT}-x")  # a prefix of the name is not the project
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
    assert [(l["name"], l["status"]) for l in lines] == [("stale drain", PASS)]


def test_a_drain_naming_no_project_is_not_guessed_stale(home):
    _drain(home, "bare", OLD, None)
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
    assert [(l["name"], l["status"]) for l in lines] == [("stale drain", PASS)]


@pytest.mark.parametrize("kind", ["systemd", "launchd"])
def test_a_borrowing_drain_whose_lender_is_current_is_not_stale(home, kind):
    _drain(home, "lender", NEW)
    _borrower(home, "borrower", "lender", kind)
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
    assert [(l["name"], l["status"]) for l in lines] == [("stale drain", PASS)]


@pytest.mark.parametrize("kind", ["systemd", "launchd"])
def test_a_borrowing_drain_whose_lender_is_stale_names_the_lenders_reload(home, kind):
    _drain(home, "lender", OLD)
    _borrower(home, "borrower", "lender", kind)
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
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
    _drain(home, "a", OLD, "core")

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


def test_a_unit_not_written_as_utf8_still_names_its_project(home):
    """A Windows `write_text` encodes the borrowed-credential note's em dash as cp1252; the
    unit's project must still be read, or the borrower drops out of the stale list."""
    _drain(home, "lender", OLD)
    units = home / ".config" / "systemd" / "user"
    (units / "gbfleet-borrower.service").write_bytes(
        (f"# gbfleet-credential: lender — borrowed; uninstall never deletes x\n"
         f"[Service]\nExecStart={_exec(PROJECT)}\n").encode("cp1252"))
    lines = setup_mod.stale_drain_lines(NEW, PROJECT)
    assert {l["detail"].split()[0] for l in lines} == {"lender", "borrower"}
