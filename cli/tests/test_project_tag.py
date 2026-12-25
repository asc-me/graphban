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

    assert args.project == "UNBD" and args.project_row is None


def test_the_help_says_id_or_tag(capsys):
    with pytest.raises(SystemExit):
        cli_mod.main(["--help"])

    out = " ".join(capsys.readouterr().out.split())
    assert "project id or tag" in out
