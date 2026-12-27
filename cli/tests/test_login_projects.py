"""`gban login` learns which projects exist, so `gban setup` has something to enable (GRPH-791).

Login stored whatever project the person typed, or nothing — and `setup` needs a project id
before it can mint a project-scoped key. Asking the deployment is the only way to know, and it
is one call the person has already earned by authenticating.

The interesting case is the LAST one here. Discovery is a convenience bolted onto an act that
already succeeded, so a projects call that fails must not fail the login: sending somebody back
to re-type a password the server already accepted is a worse outcome than an unset default.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from gban import cli as cli_mod, config
from gban.cli import main
from gban.client import Refused, Unreachable


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    # Not a git checkout: these cases are about discovery, not about the directory.
    monkeypatch.chdir(tmp_path)
    return tmp_path


class Projects:
    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.calls = rows or [], error, []

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if self.error is not None:
            raise self.error
        return self.rows


def _login(monkeypatch, rows=None, error=None, argv=None):
    server = Projects(rows, error)
    monkeypatch.setattr(cli_mod.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "alex@example.com")
    monkeypatch.setattr(cli_mod.getpass, "getpass", lambda *_: "secret")
    monkeypatch.setattr(cli_mod, "login",
                        lambda *a, **k: {"refresh_token": "r", "access_token": "a"})
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)
    code = main(argv or ["--server", "http://gb.invalid", "login"])
    return code, server


def test_one_project_becomes_the_default_without_being_asked(home, monkeypatch, capsys):
    code, _ = _login(monkeypatch, rows=[{"id": "core", "name": "Core"}])

    assert code == 0
    assert config.settings()["project"] == "core"
    assert "core" in capsys.readouterr().out


def test_several_projects_are_listed_and_none_is_chosen(home, monkeypatch, capsys):
    """Picking the first of several is a coin toss nobody sees the result of until a key
    lands in the wrong project."""
    code, _ = _login(monkeypatch, rows=[{"id": "core", "name": "Core"},
                                        {"id": "super-arc", "name": "Super Arc"}])

    assert code == 0
    assert not config.settings().get("project")
    out = capsys.readouterr().out
    assert "core" in out and "super-arc" in out
    assert "--project" in out


def test_an_explicit_project_is_never_overridden(home, monkeypatch):
    """Naming one says the thing discovery exists to guess: the only project readable is not
    chosen instead of it, even when the named one is not a readable id or tag."""
    code, server = _login(monkeypatch, rows=[{"id": "core", "name": "Core", "tag": "CORE"}],
                          argv=["--server", "http://gb.invalid", "--project", "mine", "login"])

    assert code == 0
    assert config.settings()["project"] == "mine"


@pytest.mark.parametrize("typed", ["UNBD", "unbd", "unbound"])
def test_a_named_tag_is_stored_as_its_project_id(home, monkeypatch, capsys, typed):
    """GRPH-3047: the default is what every later verb sends, and routes take the id."""
    rows = [{"id": "core", "name": "Core", "tag": "CORE"},
            {"id": "unbound", "name": "Unbound", "tag": "UNBD"}]
    code, _ = _login(monkeypatch, rows=rows,
                     argv=["--server", "http://gb.invalid", "--project", typed, "login"])

    assert code == 0
    assert config.settings()["project"] == "unbound"
    assert "unbound (UNBD), named by --project" in capsys.readouterr().out


def test_no_projects_says_so_rather_than_leaving_a_blank(home, monkeypatch, capsys):
    code, _ = _login(monkeypatch, rows=[])

    assert code == 0
    out = capsys.readouterr().out
    assert "Project: none you can read yet; one can be created in the web app" in out
    line = next(l for l in out.splitlines() if "Project:" in l)
    assert line.lower().count("project") == 1, line


@pytest.mark.parametrize("error", [Unreachable("server down"),
                                   Refused(500, "internal", "")])
def test_a_failed_project_list_does_not_fail_the_login(home, monkeypatch, capsys, error):
    """THE ONE THAT MATTERS. The password was accepted; the session is stored. Reporting a
    non-zero exit here sends somebody to re-enter a credential that already worked."""
    code, _ = _login(monkeypatch, error=error)

    assert code == 0
    assert config.session()["refresh_token"] == "r", "the session was not stored"
    out = capsys.readouterr().out
    assert "warning" in out.lower()
    assert "--project" in out


def test_json_carries_the_projects_it_saw(home, monkeypatch, capsys):
    code, _ = _login(monkeypatch, rows=[{"id": "a", "name": "A"}, {"id": "b", "name": "B"}],
                     argv=["--server", "http://gb.invalid", "--json", "login"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["projects"] == ["a", "b"]
    assert payload["project"] == ""


# --- GRPH-3038: in a git checkout the directory decides, never the stored default ----------

ROWS = [{"id": "agentledger", "name": "AgentLedger", "repos": ["github.com/acme/agentledger"]},
        {"id": "other", "name": "Other"}]


@pytest.fixture()
def checkout(tmp_path, monkeypatch):
    """A fresh git checkout, cwd'd into, with a name no project carries."""
    def make(name="brand-new", remote=""):
        repo = tmp_path / "repos" / name
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        if remote:
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", remote],
                           check=True)
        monkeypatch.chdir(repo)
        return repo
    return make


def test_an_unmatched_checkout_names_no_project_and_points_at_adopt(home, monkeypatch, capsys,
                                                                     checkout):
    """THE REPORT. A stored default from an earlier login was printed as this repo's project,
    with `gban setup` as the next step — and `gban adopt`, which creates one, never named."""
    config.save_settings(url="http://gb.invalid", project="agentledger")
    checkout("brand-new")

    code, _ = _login(monkeypatch, rows=ROWS)

    assert code == 0
    out = capsys.readouterr().out
    assert "none; this directory matches none" in out
    assert "gban adopt" in out
    assert "project agentledger" not in out
    assert "gban setup` enables delegation" not in out
    assert config.settings()["project"] == "agentledger", "the stored default was changed"


def test_an_unmatched_checkout_with_no_default_stores_none(home, monkeypatch, capsys, checkout):
    checkout("brand-new")

    code, _ = _login(monkeypatch, rows=[{"id": "core", "name": "Core"}])

    assert code == 0
    assert not config.settings().get("project")
    assert "gban adopt" in capsys.readouterr().out


@pytest.mark.parametrize("name,remote", [("agentledger", ""),
                                         ("renamed", "git@github.com:acme/agentledger.git")])
def test_a_matching_checkout_reports_its_project_over_the_stored_default(
        home, monkeypatch, capsys, checkout, name, remote):
    config.save_settings(url="http://gb.invalid", project="other")
    checkout(name, remote)

    code, _ = _login(monkeypatch, rows=ROWS)

    assert code == 0
    out = capsys.readouterr().out
    assert "agentledger, from this directory" in out
    assert "'other' is not used in this directory" in out
    assert config.settings()["project"] == "other", "a directory match replaced the default"


@pytest.mark.parametrize("by_env", [False, True])
def test_an_explicit_project_still_wins_in_an_unmatched_checkout(home, monkeypatch, capsys,
                                                                  checkout, by_env):
    config.save_settings(url="http://gb.invalid", project="agentledger")
    checkout("brand-new")
    argv = ["--server", "http://gb.invalid", "login"]
    if by_env:
        monkeypatch.setenv(config.PROJECT_ENV, "mine")
    else:
        argv = ["--server", "http://gb.invalid", "--project", "mine", "login"]

    code, server = _login(monkeypatch, rows=ROWS, argv=argv)

    assert code == 0
    assert config.settings()["project"] == "mine"
    # Listed, to turn a tag into its id (GRPH-3047); "mine" names nothing and is kept as typed.
    assert server.calls == [("GET", "/api/projects")]
    out = capsys.readouterr().out
    assert "mine, named by --project" in out


def test_no_readable_projects_names_adopt(home, monkeypatch, capsys):
    code, _ = _login(monkeypatch, rows=[])

    assert code == 0
    out = capsys.readouterr().out
    assert "gban adopt" in out
    assert "create one in the web app first" not in out


@pytest.mark.parametrize("setup,source,directory", [
    ("unmatched", "", "unmatched"),
    ("matched", "directory", "matched"),
    ("named", "named", ""),
])
def test_json_says_where_the_project_came_from(home, monkeypatch, capsys, checkout,
                                               setup, source, directory):
    config.save_settings(url="http://gb.invalid", project="other")
    checkout("agentledger" if setup == "matched" else "brand-new")
    argv = ["--server", "http://gb.invalid", "--json", "login"]
    if setup == "named":
        argv = ["--server", "http://gb.invalid", "--project", "mine", "--json", "login"]

    code, _ = _login(monkeypatch, rows=ROWS, argv=argv)

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project_source"] == source
    assert payload["directory"] == directory


def test_outside_a_checkout_the_stored_default_is_said_to_be_one(home, monkeypatch, capsys):
    config.save_settings(url="http://gb.invalid", project="agentledger")

    code, server = _login(monkeypatch, rows=ROWS)

    assert code == 0
    assert "Project: agentledger, the stored default" in capsys.readouterr().out
    assert server.calls == []
