"""PRD-40 PR 1 — the package, the session, and the config precedence (criteria 1-5, 10, 11)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from gban import config
from gban.cli import main
from gban.client import (EXIT_NO_SESSION, EXIT_REFUSED, EXIT_UNREACHABLE, NoSession,
                       Refused, Unreachable)


@pytest.fixture()
def tty(monkeypatch):
    """A stdin that claims to be a terminal. `gban login` refuses without one, so a test about
    anything else has to say which side of that it is on."""
    monkeypatch.setattr("sys.stdin", _Tty(""))


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


# ---- 2, 3: the session file ------------------------------------------------------------------

def test_login_stores_only_the_refresh_token_and_stores_it_privately(home, tty, monkeypatch, capsys):
    """2. Sabotage: store the access token too and this fails — a file that outlives its own
    expiry is a credential nobody remembers leaving there."""
    monkeypatch.setattr("gban.cli.login", lambda url, email, password, **_k: {
        "access_token": "ACCESS-DO-NOT-STORE", "refresh_token": "REFRESH-1"})
    monkeypatch.setattr("gban.cli.getpass.getpass", lambda *_: "hunter2")

    assert main(["--server", "http://gb.invalid", "login", "--email", "a@b.c"]) == 0

    path = home / config.SESSION_FILE
    stored = json.loads(path.read_text())
    assert stored["refresh_token"] == "REFRESH-1"
    assert "ACCESS-DO-NOT-STORE" not in path.read_text()
    assert config.is_private(path)
    # And the token never reaches the terminal either.
    assert "REFRESH-1" not in capsys.readouterr().out


def test_the_settings_file_is_written_and_the_second_run_needs_no_flags(home, tty, monkeypatch):
    """2. A person types `--server` once."""
    monkeypatch.setattr("gban.cli.login", lambda url, email, password, **_k: {"refresh_token": "R"})
    monkeypatch.setattr("gban.cli.getpass.getpass", lambda *_: "pw")
    main(["--server", "http://gb.invalid", "--project", "core", "login", "--email", "a@b.c"])

    assert json.loads((home / config.SETTINGS_FILE).read_text()) == {
        "project": "core", "url": "http://gb.invalid"}
    assert config.resolve(None, config.URL_ENV, "url") == "http://gb.invalid"


def test_gb_never_opens_graphbans_config_file(home, monkeypatch):
    """10 / D10. The grill's amendment, asserted by FILENAME rather than promised about which
    keys get parsed. Sabotage: read `config.json` for a fallback url and this fails."""
    (home / config.NOT_OURS).write_text(json.dumps(
        {"url": "http://wrong.invalid", "db_url": "postgresql://user:secret@db/graphban"}))

    opened: list[str] = []
    real = Path.read_text

    def watch(self, *a, **kw):
        opened.append(self.name)
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", watch)
    assert config.resolve(None, config.URL_ENV, "url") == ""
    assert config.NOT_OURS not in opened, f"gban read {config.NOT_OURS}"


def test_logout_tells_the_server_and_removes_the_file(home, monkeypatch, capsys):
    """3."""
    config.save_session("R")
    config.save_settings(url="http://gb.invalid")
    called: list[tuple] = []

    class Fake:
        def call(self, method, path, body=None):
            called.append((method, path))
            return {}

    monkeypatch.setattr("gban.cli.authenticated", lambda url: Fake())
    assert main(["logout"]) == 0
    assert called == [("POST", "/api/auth/session/logout")]
    assert not (home / config.SESSION_FILE).exists()


def test_logout_falls_back_to_sign_out_everywhere_on_a_pre_sessions_server(home, monkeypatch):
    """A server from before sessions has no `/auth/session/logout` (404). The only lever
    that server has is the token_version bump, so logout uses it rather than leaving the
    refresh token live."""
    config.save_session("R")
    config.save_settings(url="http://gb.invalid")
    called: list[tuple] = []

    class Fake:
        def call(self, method, path, body=None):
            called.append((method, path))
            if path == "/api/auth/session/logout":
                raise Refused(404, "not found")
            return {}

    monkeypatch.setattr("gban.cli.authenticated", lambda url: Fake())
    assert main(["logout"]) == 0
    assert called == [("POST", "/api/auth/session/logout"), ("POST", "/api/auth/logout")]
    assert not (home / config.SESSION_FILE).exists()


def test_password_login_names_this_machine(home, tty, monkeypatch):
    """GRPH-P137: a `gban login` is a CLI session naming the machine_id gban keeps."""
    seen: dict = {}

    def fake_login(url, email, password, **kw):
        seen.update(kw)
        return {"refresh_token": "R"}

    monkeypatch.setattr("gban.cli.login", fake_login)
    monkeypatch.setattr("gban.cli.getpass.getpass", lambda *_: "pw")
    monkeypatch.setattr("gban.cli.authenticated",
                        lambda url, act="": type("C", (), {"call": lambda *a, **k: []})())
    assert main(["--server", "http://gb.invalid", "login", "--email", "a@b.c"]) == 0
    from gban import machine as machine_mod
    ident = machine_mod.identity()
    assert seen["machine_id"] == ident["machine_id"]
    assert seen["label"] == ident["label"]


def test_client_login_and_pair_poll_send_the_machine_when_named(monkeypatch):
    """The HTTP body is where the session learns which machine signed in. An older
    server ignores the extra fields; a current one records a cli session."""
    from gban import client as client_mod
    posted: list[tuple] = []

    def call(self, method, path, body=None, *, timeout=None):
        posted.append((method, path, body or {}))
        if path == "/api/cli/pair/token":
            assert timeout == 0.5
        return {"refresh_token": "R", "status": "approved"}

    monkeypatch.setattr(client_mod.Client, "call", call)
    client_mod.login("http://gb.invalid", "a@b.c", "pw",
                     machine_id="gbm_laptop1", label="laptop")
    client_mod.pair_poll("http://gb.invalid", "dev",
                         machine_id="gbm_laptop1", label="laptop", timeout=0.5)
    assert posted[0] == ("POST", "/api/auth/login",
                         {"email": "a@b.c", "password": "pw",
                          "machine_id": "gbm_laptop1", "label": "laptop"})
    assert posted[1] == ("POST", "/api/cli/pair/token",
                         {"device_code": "dev",
                          "machine_id": "gbm_laptop1", "label": "laptop"})


def test_logout_with_no_network_still_removes_the_file_and_says_what_it_did_not_do(
        home, monkeypatch, capsys):
    """3 / D3. A person who typed logout, saw an error and left a live token on disk is the
    outcome worth avoiding. Sabotage: keep the file when the server cannot be told."""
    config.save_session("R")
    config.save_settings(url="http://gb.invalid")

    def boom(url):
        raise Unreachable("could not reach http://gb.invalid: no route to host")

    monkeypatch.setattr("gban.cli.authenticated", boom)
    assert main(["logout"]) == 0
    assert not (home / config.SESSION_FILE).exists(), "a live token was left on disk"
    err = capsys.readouterr().out
    assert "the server was not told" in err
    assert "stays valid until it expires" in err


def test_logging_out_of_an_already_dead_session_is_not_an_error(home, monkeypatch):
    """3. The person asked to be logged out and they are."""
    config.save_session("R")
    config.save_settings(url="http://gb.invalid")

    def dead(url):
        raise NoSession("refresh token revoked")

    monkeypatch.setattr("gban.cli.authenticated", dead)
    assert main(["logout"]) == 0
    assert not (home / config.SESSION_FILE).exists()


# ---- 4: the three failures are told apart by structure, not prose ----------------------------

def test_an_expired_session_says_what_to_do_and_exits_three(home, monkeypatch, capsys):
    """4. Sabotage: let the 401 through and a person gets a traceback instead of one
    instruction."""
    config.save_settings(url="http://gb.invalid")

    def dead(url):
        raise NoSession("refresh token revoked")

    monkeypatch.setattr("gban.cli.authenticated", dead)
    assert main(["whoami"]) == EXIT_NO_SESSION
    err = capsys.readouterr().err
    assert "refresh token revoked" in err and "\n  gban login" in err


def test_an_unreachable_server_is_a_different_exit_code_from_an_expired_session(
        home, monkeypatch, capsys):
    """4. The two send a reader to different places, so they are different codes."""
    config.save_settings(url="http://gb.invalid")

    def gone(url):
        raise Unreachable("could not reach http://gb.invalid: no route to host")

    monkeypatch.setattr("gban.cli.authenticated", gone)
    assert main(["whoami"]) == EXIT_UNREACHABLE
    assert "could not reach" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gb.example.com", "ftp://gb.example.com"])
def test_a_url_that_is_not_http_is_refused_before_anything_is_opened(url, monkeypatch):
    """GRPH-1112. urlopen reads `file:` too, and would send the credential along. Sabotage:
    delete the scheme check and urlopen is reached, so this fails."""
    from gban.client import Client

    def opened(*_args, **_kwargs):
        raise AssertionError("urlopen was reached")

    monkeypatch.setattr("gban.client.urllib.request.urlopen", opened)
    with pytest.raises(Unreachable, match="not an http\\(s\\) URL"):
        Client(url, api_key="KEY").call("GET", "/api/whoami")


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "https://gb.example.com/"])
def test_an_http_or_https_server_url_still_reaches_urlopen(url, monkeypatch):
    """GRPH-1112. The check must not refuse a configured server URL gban is meant to use."""
    from gban.client import Client
    seen = []

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return b'{"ok": true}'

    def opened(request, timeout):
        seen.append(request.full_url)
        return _Response()

    monkeypatch.setattr("gban.client.urllib.request.urlopen", opened)
    assert Client(url, api_key="KEY").call("GET", "/api/whoami") == {"ok": True}
    assert seen == [url.rstrip("/") + "/api/whoami"]


def test_a_refusal_is_printed_in_the_servers_own_words_with_its_hint(home, monkeypatch, capsys):
    """4 / D8. Sabotage: re-word the refusal and this fails — the client would then hold a
    second copy of a rule the server already enforces."""
    config.save_settings(url="http://gb.invalid")

    def refused(url):
        raise Refused(409, "GB-A1's credential permits only 'worker'",
                      "mint a role-narrowed credential in the Fleet view")

    monkeypatch.setattr("gban.cli.authenticated", refused)
    assert main(["whoami"]) == 1
    err = capsys.readouterr().err
    assert "credential permits only 'worker'" in err
    assert "mint a role-narrowed credential" in err


# ---- GRPH-928 / GRPH-2687: whoami resolves by directory first, and says so ------------------

class _WhoamiClient:
    """A fake authenticated client that answers /api/auth/me and /api/projects."""
    def __init__(self, projects):
        self._projects = projects

    def call(self, method, path, body=None):
        if path == "/api/auth/me":
            return {"email": "agent@test.com", "id": "GRPH-A1"}
        if path == "/api/projects":
            return self._projects
        return {}


_TWO = [{"id": "agentledger", "name": "Agent Ledger"}, {"id": "super-arc", "name": "Super Arc"}]


def _whoami_in(tmp_path, monkeypatch, dirname, projects):
    config.save_settings(url="http://gb.invalid", project="agentledger")
    cwd = tmp_path / dirname
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr("gban.cli.authenticated", lambda url, **kw: _WhoamiClient(projects))


def test_whoami_in_repository_b_prints_b_from_the_directory_not_the_stored_default(
        home, tmp_path, monkeypatch, capsys):
    """GRPH-2687 acceptance. Stored default A (`agentledger`), standing in repository B
    (`super-arc`): whoami prints B and says it came from the directory.

    Sabotage: put the stored default ahead of the directory in `_reading_project` and this
    fails — whoami goes back to naming the wrong repository's project."""
    _whoami_in(tmp_path, monkeypatch, "super-arc", _TWO)
    assert main(["whoami"]) == 0
    out = capsys.readouterr().out
    assert "super-arc, from this directory" in out
    assert "stored default 'agentledger' is not used" in out


def test_whoami_json_carries_the_directory_project_and_its_source(
        home, tmp_path, monkeypatch, capsys):
    _whoami_in(tmp_path, monkeypatch, "super-arc", _TWO)
    assert main(["--json", "whoami"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project"] == "super-arc"
    assert payload["project_source"] == "directory"


def test_whoami_outside_any_checkout_uses_the_stored_default_and_says_so(
        home, tmp_path, monkeypatch, capsys):
    """The directory names nothing known — the stored default is used, labelled as such."""
    _whoami_in(tmp_path, monkeypatch, "somewhere-else", _TWO)
    assert main(["--json", "whoami"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project"] == "agentledger"
    assert payload["project_source"] == "stored"


def test_whoami_is_silent_when_cwd_matches_configured_project(
        home, tmp_path, monkeypatch, capsys):
    _whoami_in(tmp_path, monkeypatch, "agentledger", _TWO)
    assert main(["whoami"]) == 0
    out = capsys.readouterr().out
    assert "WARNING" not in out
    assert "Project: agentledger, from this directory" in out
    assert "not used" not in out


def test_whoami_warns_when_a_named_project_differs_from_the_directory(
        home, tmp_path, monkeypatch, capsys):
    """A named project wins (it is an instruction), but standing in another project's
    repository is still worth a line (GRPH-928)."""
    _whoami_in(tmp_path, monkeypatch, "super-arc", _TWO)
    assert main(["--json", "--project", "agentledger", "whoami"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project"] == "agentledger"
    assert payload["project_source"] == "named"
    assert payload["cwd_project"] == "super-arc"


# ---- 10: --json is the machine-readable path -------------------------------------------------

def test_json_output_is_parsed_and_carries_no_human_rendering(home, tty, monkeypatch, capsys):
    """10. No automated assertion reads the human format anywhere, which is what keeps it free
    to improve."""
    monkeypatch.setattr("gban.cli.login", lambda url, email, password, **_k: {"refresh_token": "R"})
    monkeypatch.setattr("gban.cli.getpass.getpass", lambda *_: "pw")
    main(["--server", "http://gb.invalid", "--json", "login", "--email", "a@b.c"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["server"] == "http://gb.invalid" and payload["user"] == "a@b.c"
    assert "signed in to" not in json.dumps(payload), "the human rendering leaked into --json"


# ---- 11: the credential appears in no output -------------------------------------------------

def test_no_command_prints_a_token(home, monkeypatch, capsys):
    """11. Sabotage: echo the session on login and this fails."""
    monkeypatch.setattr("gban.cli.login", lambda url, email, password, **_k: {
        "access_token": "AAA-SECRET", "refresh_token": "RRR-SECRET"})
    monkeypatch.setattr("gban.cli.getpass.getpass", lambda *_: "pw")
    main(["--server", "http://gb.invalid", "login", "--email", "a@b.c"])
    main(["--server", "http://gb.invalid", "--json", "login", "--email", "a@b.c"])
    seen = capsys.readouterr()
    for secret in ("AAA-SECRET", "RRR-SECRET", "pw"):
        assert secret not in seen.out and secret not in seen.err


# ---- config precedence (D10) -----------------------------------------------------------------

def test_precedence_is_flag_then_environment_then_file(home, monkeypatch):
    config.save_settings(url="http://from-file.invalid")
    assert config.resolve(None, config.URL_ENV, "url") == "http://from-file.invalid"
    monkeypatch.setenv(config.URL_ENV, "http://from-env.invalid")
    assert config.resolve(None, config.URL_ENV, "url") == "http://from-env.invalid"
    assert config.resolve("http://from-flag.invalid", config.URL_ENV, "url") \
        == "http://from-flag.invalid"


# ---- D3: the session file is written by `login` and by nothing else --------------------------

def test_authenticating_does_not_rewrite_the_session_file(home, monkeypatch):
    """D3. `/api/auth/refresh` does NOT consume the token presented — validity keys on
    `token_version` — so writing the new one back buys nothing and manufactures a race between
    concurrent invocations that does not otherwise exist.

    Sabotage: save the returned refresh token in `authenticated()` and this fails.
    """
    from gban import client as client_mod

    config.save_settings(url="http://gb.invalid")
    config.save_session("REFRESH-ORIGINAL")
    before = (home / config.SESSION_FILE).read_text()

    monkeypatch.setattr(client_mod.Client, "call",
                        lambda self, method, path, body=None: {
                            "access_token": "ACCESS-NEW", "refresh_token": "REFRESH-ROTATED"})
    session = client_mod.authenticated("http://gb.invalid")

    assert session.token == "ACCESS-NEW"
    after = (home / config.SESSION_FILE).read_text()
    assert after == before, "authenticating rewrote the session file"
    assert "REFRESH-ROTATED" not in after


def test_two_invocations_can_authenticate_from_the_same_stored_token(home, monkeypatch):
    """The property that makes the above safe: the presented token stays valid, so a second
    process is not locked out by the first."""
    from gban import client as client_mod

    config.save_session("REFRESH-ORIGINAL")
    seen: list[dict] = []

    def call(self, method, path, body=None):
        seen.append(body or {})
        return {"access_token": f"ACCESS-{len(seen)}"}

    monkeypatch.setattr(client_mod.Client, "call", call)
    first = client_mod.authenticated("http://gb.invalid")
    second = client_mod.authenticated("http://gb.invalid")

    assert first.token != second.token
    assert [b.get("refresh_token") for b in seen] == ["REFRESH-ORIGINAL", "REFRESH-ORIGINAL"]


class _Tty(io.StringIO):
    """Stdin that claims to be a terminal, so the refusal above is not what is under test."""

    def isatty(self) -> bool:
        return True


# ---- what the deployed walk found (criterion 13) ----------------------------------------------

def test_login_refuses_outright_when_there_is_no_terminal(home, monkeypatch, capsys):
    """`getpass` falls back to a plain ECHOING read when it cannot turn echo off, and warns
    about it — a warning that arrives after the person has decided to type. The walk hit this
    through a command runner with no tty and got `Warning: Password input may be echoed`
    followed by a traceback. Refusing is the only safe branch.

    Sabotage: let it prompt anyway and this fails."""
    monkeypatch.setattr("sys.stdin", io.StringIO("secret\n"))
    asked = []
    monkeypatch.setattr("gban.cli.getpass.getpass", lambda *a: asked.append(a) or "secret")
    monkeypatch.setattr("gban.cli.login", lambda *a: asked.append("posted") or {})

    assert main(["--server", "http://gb.invalid", "login",
                 "--email", "alex@example.com"]) == EXIT_REFUSED
    assert asked == [], "it must not reach the prompt, let alone the server"
    err = capsys.readouterr().err
    assert "needs a terminal" in err and "echo" in err


@pytest.mark.parametrize("ending", [EOFError, KeyboardInterrupt])
def test_a_cancelled_login_is_one_line_and_not_a_traceback(home, monkeypatch, capsys, ending):
    """Criterion 4's rule, applied to the other end of the session. Input running out is what
    the walk actually hit — under a tty that lies, or a terminal closing mid-prompt — and
    ctrl-C is what people do on purpose. A stack trace answers neither."""
    monkeypatch.setattr("sys.stdin", _Tty("secret\n"))

    def interrupted(*_args):
        raise ending

    monkeypatch.setattr("gban.cli.getpass.getpass", interrupted)
    assert main(["--server", "http://gb.invalid", "login",
                 "--email", "alex@example.com"]) == EXIT_REFUSED
    assert "cancelled" in capsys.readouterr().err
