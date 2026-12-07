"""GRPH-2297 — `gban fleet` names its key source, never the key."""
from __future__ import annotations

import hashlib

from gban import config, doctor
from gban.cli import main


def _setup(monkeypatch, tmp_path):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "home"))
    monkeypatch.setenv(config.URL_ENV, "http://box.example:8080")
    monkeypatch.setenv(config.PROJECT_ENV, "agentledger")
    monkeypatch.setenv("GBAN_ADAPTER", "claude")
    monkeypatch.delenv("GBFLEET_API_KEY", raising=False)
    monkeypatch.delenv("GRAPHBAN_API_KEY", raising=False)
    monkeypatch.setattr("gban.cli.doctor_mod.find_supervisor", lambda: "/bin/true")
    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: type("R", (), {"returncode": 0})())


def test_source_line_names_stored_key_with_fingerprint_and_no_secret(
        monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    secret = "gbk_supersecretvalue123"
    monkeypatch.setattr(config, "stored_supervisor_key", lambda project: secret)
    monkeypatch.setattr(doctor, "_harness_supervisor_keys", lambda repo: [])
    assert main(["fleet", "until", "--dry-run", "--prd", "P1"]) == 0
    err = capsys.readouterr().err
    assert "stored for this project" in err
    assert hashlib.sha256(secret.encode()).hexdigest()[:8] in err
    assert secret not in err


def test_caller_gbfleet_key_wins_and_empty_falls_through(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "stored_supervisor_key", lambda project: "stored-key-value")
    monkeypatch.setattr(doctor, "_harness_supervisor_keys", lambda repo: [])
    monkeypatch.setenv("GBFLEET_API_KEY", "caller-key-value")
    main(["fleet", "ps"])
    err = capsys.readouterr().err
    assert "$GBFLEET_API_KEY" in err and "caller-key-value" not in err
    monkeypatch.setenv("GBFLEET_API_KEY", "")
    main(["fleet", "ps"])
    err = capsys.readouterr().err
    assert "stored for this project" in err and "stored-key-value" not in err


def test_install_uninstall_install_hands_the_stored_key_with_no_person_step(
        monkeypatch, tmp_path, capsys):
    """GRPH-2297 D2, the gban half. No key in the environment: `gban fleet service install
    --name <new> -- …` runs gbfleet with the stored key in `$GBFLEET_API_KEY` (gbfleet writes
    `<new>.env` 0600 from it — fleet/tests/test_service.py covers that half), never in argv.
    An uninstall, then the same install, hands it again: no person step in between.

    Sabotage: hand `child_environment("")` in `cmd_fleet` and every install here fails.
    """
    _setup(monkeypatch, tmp_path)
    stored = "gbk_stored_project_key"
    monkeypatch.setattr(config, "stored_supervisor_key", lambda project: stored)
    monkeypatch.setattr(doctor, "_harness_supervisor_keys", lambda repo: [])
    runs: list[tuple[list[str], dict]] = []

    def record(argv, **kw):
        runs.append((list(argv), dict(kw.get("env") or {})))
        return type("R", (), {"returncode": 0})()
    monkeypatch.setattr("gban.cli.subprocess.run", record)
    install = ["fleet", "service", "install", "--name", "GRPH-PNEW", "--",
               "--repo", str(tmp_path), "--prd", "GRPH-PNEW"]
    for words in (install, ["fleet", "service", "uninstall", "--name", "GRPH-PNEW"], install):
        assert main(words) == 0
    supervisor = [(argv, env) for argv, env in runs if argv[0] == "/bin/true"]
    assert [argv[1:3] for argv, _ in supervisor] == [
        ["service", "install"], ["service", "uninstall"], ["service", "install"]]
    for argv, env in supervisor:
        assert env.get("GBFLEET_API_KEY") == stored
        assert stored not in argv
    assert supervisor[0][0] == supervisor[2][0], "the reinstall was not the same command"
    assert stored not in capsys.readouterr().err
