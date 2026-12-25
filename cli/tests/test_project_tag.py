"""`--project` takes a project's id or its tag, and a value naming nothing is refused (GRPH-3047).

People read the tag on every item (`UNBD`); every route takes the id (`unbound`). Before this,
`gban --project UNBD seats` said only `project not found`, and `gban --project nonsense-xyz adopt`
printed a normal plan "onto nonsense-xyz" — a plan shown for approval naming a project that
does not exist.
"""
from __future__ import annotations

import pytest

from gban import cli as cli_mod, config
from gban.client import NoSession

URL = "http://gb.invalid"
ROWS = [{"id": "unbound", "name": "Unbound", "tag": "UNBD"},
        {"id": "core", "name": "Core", "tag": "CORE"},
        # Its id is another project's tag; the id wins.
        {"id": "UNBD", "name": "Clash", "tag": "CLSH"}]


class Session:
    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if (method, path) == ("GET", "/api/projects"):
            return [dict(r) for r in ROWS]
        if method == "GET" and path.startswith("/api/fleet?"):
            return {"agents": [], "seats": [], "keys": []}
        if (method, path) == ("GET", "/api/auth/me"):
            return {"id": "u1", "email": "a@b.c"}
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture()
def session(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    server = Session()
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)
    return server


@pytest.mark.parametrize("typed, want", [
    ("unbound", "unbound"), ("UNBD", "UNBD"), ("unbd", "unbound"), ("Unbd", "unbound"),
    ("CORE", "core"), ("clsh", "UNBD"),
])
def test_a_person_verb_sends_the_id_the_value_names(session, typed, want):
    assert cli_mod.main(["--json", "--server", URL, "--project", typed, "seats"]) == 0

    assert ("GET", f"/api/fleet?project_id={want}") in session.calls


@pytest.mark.parametrize("typed, want", [
    ("unbound", "unbound"), ("unbd", "unbound"), ("UNBD", "UNBD")])
def test_a_value_after_the_verb_is_resolved_the_same_way(session, typed, want):
    """GRPH-3046 takes `--project` there too."""
    assert cli_mod.main(["seats", "--json", "--server", URL, "--project", typed]) == 0

    assert ("GET", f"/api/fleet?project_id={want}") in session.calls


def test_the_environment_is_resolved_the_same_way(session, monkeypatch):
    monkeypatch.setenv(config.PROJECT_ENV, "unbd")

    assert cli_mod.main(["--json", "--server", URL, "seats"]) == 0

    assert ("GET", "/api/fleet?project_id=unbound") in session.calls


def test_a_value_naming_nothing_is_sent_as_typed_for_the_server_to_answer(session):
    """Only `setup` and `adopt` refuse it here; nothing is guessed in its place."""
    assert cli_mod.main(["--json", "--server", URL, "--project", "nope", "seats"]) == 0

    assert ("GET", "/api/fleet?project_id=nope") in session.calls


def test_no_session_changes_nothing_and_asks_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)

    def none(url, act=""):
        raise NoSession("no stored session", act=act)

    monkeypatch.setattr(cli_mod, "authenticated", none)
    args = cli_mod._parser().parse_args(["--server", URL, "--project", "UNBD", "seats"])
    cli_mod._resolve_named_project(args)

    assert args.project == "UNBD" and args.project_rows == []


def test_the_help_says_id_or_tag(capsys):
    with pytest.raises(SystemExit):
        cli_mod.main(["--help"])

    out = " ".join(capsys.readouterr().out.split())
    assert "project id or tag" in out


def test_a_verbs_own_help_says_id_or_tag(capsys):
    with pytest.raises(SystemExit):
        cli_mod.main(["adopt", "--help"])

    assert "project id or tag" in " ".join(capsys.readouterr().out.split())


# --- what the environment does NOT say (`_project_flag`) -----------------------------------


def _scan(monkeypatch, tmp_path, *flags):
    seen = {}

    def run_scan(start, sha, call, **kw):
        seen.update(kw)
        return {"dry_run": True, "sha": "abc"}

    monkeypatch.setenv(config.API_KEY_ENV, "al_key")
    monkeypatch.setattr(cli_mod.scan_mod, "run_scan", run_scan)
    argv = ["--server", URL, *flags, "scan", "--repo", str(tmp_path), "--dry-run"]
    assert cli_mod.main(argv) == 0
    return seen["project_named"]


def test_scan_keeps_its_wrong_repository_refusal_when_only_the_environment_names_a_project(
        session, tmp_path, monkeypatch):
    """`scan.check_repo` lets another repository through only for a typed `--project`."""
    monkeypatch.setenv(config.PROJECT_ENV, "unbound")

    assert _scan(monkeypatch, tmp_path) is False
    assert _scan(monkeypatch, tmp_path, "--project", "unbound") is True


def test_adopt_all_runs_when_only_the_environment_names_a_project(session, monkeypatch, capsys):
    monkeypatch.setenv(config.PROJECT_ENV, "unbound")
    monkeypatch.setattr(cli_mod, "cmd_adopt_all", lambda args: 0)

    assert cli_mod.main(["--server", URL, "adopt", "--all"]) == 0
    assert cli_mod.main(["--server", URL, "--project", "unbd", "adopt", "--all"]) != 0
    assert "--project names one project" in capsys.readouterr().err
    assert cli_mod.main(["--server", URL, "adopt", "--all", "--project", "unbd"]) != 0
    assert "--project names one project" in capsys.readouterr().err


# --- output names the project as `core (CORE)` ---------------------------------------------


@pytest.mark.parametrize("verb", [
    ["whoami"], ["doctor", "--no-report"], ["scan", "--dry-run"], ["code", "map", "--dry-run"],
    ["stack", "map", "--dry-run"], ["swamp", "setup"]], ids=lambda v: v[0])
def test_every_verb_that_names_the_project_names_its_id_and_tag(session, tmp_path, monkeypatch,
                                                                capsys, verb):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(config.API_KEY_ENV, "al_key")
    monkeypatch.setattr(cli_mod.scan_mod, "run_scan",
                        lambda *a, **k: {"dry_run": True, "sha": "abc"})
    monkeypatch.setattr(cli_mod.doctor_mod, "run", lambda *a, **k: ([], 0))
    monkeypatch.setattr(cli_mod.swamp_mod, "setup", lambda *a, **k: ([], 0))

    cli_mod.main(["--server", URL, "--project", "core", *verb])

    got = capsys.readouterr()
    assert "core (CORE)" in got.out + got.err


def test_a_project_the_directory_names_is_shown_the_same_way(session, tmp_path, monkeypatch,
                                                             capsys):
    here = tmp_path / "core"
    here.mkdir()
    monkeypatch.chdir(here)

    assert cli_mod.main(["--server", URL, "whoami"]) == 0

    assert "project core (CORE) (" in capsys.readouterr().out


def test_the_hourly_poll_is_given_the_id(session, monkeypatch):
    """It picks a stored key by project id, so it runs after the tag is resolved."""
    seen = []
    monkeypatch.setattr(cli_mod.playbooks, "poll",
                        lambda url, repo, **kw: seen.append(kw["project"]) or {"note": ""})
    monkeypatch.setattr(cli_mod.playbooks, "checkout", lambda here: here)

    assert cli_mod.main(["--json", "--server", URL, "--project", "unbd", "seats"]) == 0

    assert seen == ["unbound"]
