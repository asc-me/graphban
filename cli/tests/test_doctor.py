"""PRD-40 PR 2 — `gban doctor` and the `gban fleet` pass-through (criteria 6, 7)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from gban import config, doctor, gitignore
from gban.cli import main
from gban.client import EXIT_NO_SUPERVISOR, NoSession, Refused, Unreachable


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    # Isolate harness dests too: resolve_supervisor_key reads them when the env
    # has no key, and the developer's ~/.claude.json / ~/.grok/config.toml must
    # not leak a real gb_sk_ into these tests (GRPH-782).
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(tmp_path / "claude.json"))
    monkeypatch.setenv("GROK_CONFIG_PATH", str(tmp_path / "grok" / "config.toml"))
    # dest lookup uses cwd as the repo; a real checkout's `.mcp.json` must not leak in.
    monkeypatch.chdir(tmp_path)
    # Clear gban's knobs AND the supervisor's key. A fleet seat exports
    # GBFLEET_API_KEY into the parent; leaving it would make child_environment
    # keep the host value and silently skip the GRAPHBAN→GBFLEET translation
    # the credential-forwarding tests assert (GRPH-776).
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV,
                doctor.SUPERVISOR_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    config.save_settings(url="http://gb.invalid", project="core")
    return tmp_path


class _Server:
    """A ledger that answers, or refuses, whatever the test needs."""

    def __init__(self, fleet=None, me=None, error=None):
        self.fleet = fleet or {"agents": []}
        self.me = me or {"email": "alex@example.com"}
        self.error = error

    def call(self, method, path, body=None):
        if self.error is not None:
            raise self.error
        return self.me if path.startswith("/api/auth/me") else self.fleet


def _lines(monkeypatch, server, home, *, gbfleet=None):
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: server)
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: gbfleet)
    if gbfleet:
        class Done:
            returncode, stdout, stderr = 0, "PASS  repo  clean", ""
        monkeypatch.setattr("gban.doctor.subprocess.run", lambda *a, **kw: Done())
    # `home` is not a git repository, so the gitignore check is silent and these
    # tests stay about the two halves they name. A real checkout is covered in
    # `test_gitignore.py`.
    return doctor.run("http://gb.invalid", "core", "", repo=home)


# ---- 6: both halves, and neither silences the other ------------------------------------------

def test_every_line_says_which_side_it_came_from(home, monkeypatch):
    """6. A line that does not say where it came from sends a reader to the wrong machine."""
    lines, code = _lines(monkeypatch, _Server(), home, gbfleet="/usr/bin/gbfleet")
    assert {l["side"] for l in lines} == {"ledger", "local"}
    assert code == 0


def test_the_ledger_half_is_reported_even_with_no_gbfleet_installed(home, monkeypatch):
    """6. Sabotage: return early when `gbfleet` is missing and the half that needs no
    supervisor disappears with it."""
    lines, code = _lines(monkeypatch, _Server(), home, gbfleet=None)
    ledger = [l for l in lines if l["side"] == "ledger"]
    assert any(l["status"] == "PASS" for l in ledger)
    local = [l for l in lines if l["side"] == "local"]
    assert local and local[0]["status"] == "UNKNOWN"
    assert "not installed here" in local[0]["detail"]
    # UNKNOWN is not a failure: a laptop without the supervisor is not a broken setup.
    assert code == 0


def test_an_unreachable_server_is_unknown_not_a_pass_and_not_a_fail(home, monkeypatch):
    """6. 'We could not tell' must never render as 'nothing is wrong'."""
    server = _Server(error=Unreachable("could not reach http://gb.invalid: no route to host"))
    monkeypatch.setattr("gban.doctor.authenticated",
                        lambda url: (_ for _ in ()).throw(
                            Unreachable("could not reach http://gb.invalid")))
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    lines, code = doctor.run("http://gb.invalid", "core", "", repo=home)
    assert [l["status"] for l in lines if l["side"] == "ledger"] == ["UNKNOWN"]
    assert code == 0


def test_the_three_ledger_failures_are_three_different_lines(home, monkeypatch):
    """6 / D7. They send a reader to three different places."""
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)

    monkeypatch.setattr("gban.doctor.authenticated",
                        lambda url: (_ for _ in ()).throw(NoSession("no stored session")))
    expired, _ = doctor.run("http://gb.invalid", "core", "", repo=home)
    assert expired[0]["name"] == "session" and "gban login" in expired[0]["detail"]

    monkeypatch.setattr("gban.doctor.authenticated",
                        lambda url: _Server(error=Refused(404, "project not found")))
    refused, code = doctor.run("http://gb.invalid", "core", "", repo=home)
    assert code == 1
    assert any(l["name"] == "session" and l["status"] == "FAIL" for l in refused)


def test_a_quarantined_or_refused_agent_is_named(home, monkeypatch):
    """6. The two states that are the whole reason a person runs this — and WHICH agent,
    because 'one agent is quarantined' and 'which one' are different amounts of help."""
    fleet = {"agents": [
        {"id": "SA-A4", "state": "idle", "last_refusal": {
            "tool": "mint_enrolment", "count": 2,
            "reason": "mint_enrolment requires role 'planner'; SA-A4 is registered as 'worker'"}},
        {"id": "SA-A9", "state": "quarantined"},
    ]}
    lines, code = _lines(monkeypatch, _Server(fleet=fleet), home, gbfleet=None)
    text = doctor.render(lines)
    assert "SA-A4" in text and "refused mint_enrolment x2" in text
    assert "SA-A9" in text and "quarantined" in text
    assert code == 1, "an agent being refused every call is a FAIL, not a note"


def test_the_exit_code_is_the_worst_finding_across_both_halves(home, monkeypatch):
    """6. Never whichever half ran last. Sabotage: take the local half's code and a ledger
    failure reports success."""
    fleet = {"agents": [{"id": "A1", "state": "quarantined"}]}
    lines, code = _lines(monkeypatch, _Server(fleet=fleet), home, gbfleet="/usr/bin/gbfleet")
    assert [l["status"] for l in lines if l["side"] == "local"] == ["PASS"]
    assert code == 1


# ---- 7: the pass-through ---------------------------------------------------------------------

def test_gb_fleet_returns_the_supervisors_exit_code_unchanged(home, monkeypatch):
    """7 / D5. 75 is stuck, 69 an unreachable endpoint, 55 a spent budget. Sabotage: map a
    non-zero onto one 'pass-through failed' code and this fails."""
    seen = {}

    class Done:
        returncode = 75

    monkeypatch.setattr("gban.cli.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv), Done())[1])
    assert main(["fleet", "up", "--adapter", "claude"]) == 75
    assert seen["argv"][:3] == ["/usr/bin/gbfleet", "up", "--adapter"]


def test_gb_fleet_fills_in_the_server_and_project_it_already_knows(home, monkeypatch):
    seen = {}

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv), Done())[1])
    assert main(["fleet", "up"]) == 0
    assert "--server" in seen["argv"] and "http://gb.invalid" in seen["argv"]
    assert "--project" in seen["argv"] and "core" in seen["argv"]


def test_an_explicit_server_is_not_overridden(home, monkeypatch):
    seen = {}

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv), Done())[1])
    main(["fleet", "ps", "--server", "http://other.invalid"])
    assert seen["argv"].count("--server") == 1
    assert "http://gb.invalid" not in seen["argv"]


def test_a_separator_inside_the_gbfleet_args_reaches_gbfleet(home, monkeypatch, tmp_path):
    """`service install --name X -- <until args>` splits on that `--`. Stripping it made
    gbfleet read `--repo` as its own flag and refuse. Sabotage: drop every `--` again and
    this fails.

    The repo is a path `Path.is_absolute` accepts on every platform. A literal `/r`
    is absolute on POSIX and, on Windows, a path with no drive: pathlib calls it
    relative and resolving it glues on the current drive (GRPH-3720).
    """
    seen = {}

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv), Done())[1])
    repo = str(tmp_path)
    main(["fleet", "service", "install", "--name", "P1", "--", "--repo", repo, "--prd", "P1"])
    assert seen["argv"][:8] == ["/usr/bin/gbfleet", "service", "install", "--name", "P1",
                                "--", "--repo", repo]


def test_a_leading_separator_is_still_dropped(home, monkeypatch):
    seen = {}

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv), Done())[1])
    main(["fleet", "--", "ps"])
    assert seen["argv"][:2] == ["/usr/bin/gbfleet", "ps"]


def test_a_missing_supervisor_says_how_to_install_it(home, monkeypatch, capsys):
    """7. Exit 4, its own code, so it cannot be confused with something gbfleet said.

    Patches `find_supervisor` rather than `shutil.which`: the lookup now also checks beside
    this interpreter, and a test that stubbed only one half would pass while the other found
    a real gbfleet on the machine running it."""
    monkeypatch.setattr("gban.cli.doctor_mod.find_supervisor", lambda: "")
    assert main(["fleet", "ps"]) == EXIT_NO_SUPERVISOR
    assert doctor.INSTALL_SUPERVISOR in capsys.readouterr().err


def test_the_credential_reaches_gbfleet_in_the_environment_never_argv(home, monkeypatch):
    """D5. `ps` shows argv to every process on the machine."""
    seen = {}
    monkeypatch.setenv(config.API_KEY_ENV, "gb_sk_SECRET")
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/gbfleet")

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env") or {}
        return Done()

    monkeypatch.setattr("gban.doctor.subprocess.run", run)
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: _Server())
    doctor.run("http://gb.invalid", "core", "gb_sk_SECRET")

    assert "gb_sk_SECRET" not in " ".join(seen["argv"])
    assert seen["env"].get("GBFLEET_API_KEY") == "gb_sk_SECRET"


def test_doctor_json_is_parsed_and_the_human_rendering_is_absent(home, monkeypatch, capsys):
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: _Server())
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    main(["--json", "doctor"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert all("side" in line for line in payload["lines"])


# ---- what the deployed walk found (criterion 13) ----------------------------------------------

def test_the_local_summary_line_says_what_happened_not_the_childs_banner(home, monkeypatch):
    """The walk read `FAIL local gbfleet  gbfleet 0.1.0 doctor` — a version number standing
    where the reason belongs. The child's report is a REPORT, in its own field; promoting
    some line of it into `detail` would be parsing the supervisor's output, which is the one
    thing D5 is careful not to do."""
    class Done:
        returncode, stdout, stderr = 1, "gbfleet 0.1.0 doctor\n\n  [FAIL] api key — unset\n", ""

    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.doctor.subprocess.run", lambda *a, **kw: Done())
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: _Server())
    lines, code = doctor.run("http://gb.invalid", "core", "", repo=home)
    local_line = [l for l in lines if l["side"] == "local"][0]
    assert "0.1.0" not in local_line["detail"], "the child's banner is not this line's reason"
    assert "exited 1" in local_line["detail"]
    assert "[FAIL] api key" in local_line["report"], "the report is kept, in its own field"
    assert code == 1


def test_the_childs_report_is_indented_under_its_summary(home, monkeypatch):
    """A reader scanning the summary column must be able to skip a page of somebody else's
    report without losing the two lines they came for."""
    class Done:
        returncode, stdout, stderr = 0, "gbfleet 0.1.0 doctor\n  [PASS] repository\n", ""

    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.doctor.subprocess.run", lambda *a, **kw: Done())
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: _Server())
    lines, _ = doctor.run("http://gb.invalid", "core", "", repo=home)
    rendered = doctor.render(lines).splitlines()

    summary = [i for i, r in enumerate(rendered) if r.startswith("PASS") and "local" in r][0]
    assert rendered[summary + 1].startswith("    "), "the report must not sit in column zero"
    assert not any(r.startswith("gbfleet 0.1.0") for r in rendered)


# ---- what an independent reviewer found by bouncing this -------------------------------------

def test_gban_fleet_hands_the_supervisor_the_same_credential_doctor_does(home, monkeypatch):
    """THE BOUNCE. `doctor` translated $GRAPHBAN_API_KEY into $GBFLEET_API_KEY for its child;
    `gban fleet` was a bare subprocess.run and did not. So on a machine set up the way this
    tool's own premise assumes — one key exported under gban's name — `gban doctor` reported
    the local half green using a credential it manufactured, and `gban fleet up` (which
    `gban seats issue` sends people to BY NAME) started the supervisor with nothing.

    `gbfleet` reads only $GBFLEET_API_KEY and scores its absence FAIL, so the doctor was
    certifying a local half the next command could not reproduce.

    Sabotage: drop the env from cmd_fleet and this fails."""
    seen = {}
    monkeypatch.setenv(config.API_KEY_ENV, "gb_sk_SECRET")
    monkeypatch.delenv("GBFLEET_API_KEY", raising=False)
    monkeypatch.setattr("gban.cli.shutil.which", lambda name: "/usr/bin/gbfleet")

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv, env=kw.get("env") or {}),
                                            Done())[1])
    assert main(["fleet", "up", "--seats-file", "s.txt"]) == 0

    assert seen["env"].get("GBFLEET_API_KEY") == "gb_sk_SECRET"
    assert "gb_sk_SECRET" not in " ".join(seen["argv"]), "never argv; ps shows it to everyone"


def test_a_credential_the_caller_set_for_the_supervisor_is_not_overwritten(home, monkeypatch):
    """Somebody who exported $GBFLEET_API_KEY deliberately — to run the supervisor on a
    different credential from the one `gban` uses — means it."""
    seen = {}
    monkeypatch.setenv(config.API_KEY_ENV, "gb_sk_GBAN")
    monkeypatch.setenv("GBFLEET_API_KEY", "gb_sk_THEIRS")
    monkeypatch.setattr("gban.cli.shutil.which", lambda name: "/usr/bin/gbfleet")

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(env=kw.get("env") or {}), Done())[1])
    main(["fleet", "ps"])
    assert seen["env"]["GBFLEET_API_KEY"] == "gb_sk_THEIRS"


def _stub_supervisor(monkeypatch, seen):
    """`gban fleet` looks up the binary in doctor, then launches it via cli.subprocess."""
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/gbfleet")

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv, env=kw.get("env") or {}),
                                            Done())[1])


def test_gban_fleet_uses_the_setup_written_mcp_key_when_the_env_has_none(home, monkeypatch):
    """THE REMAINING HOLE. After `gban login` + `gban setup`, a terminal has a session
    and a minted key in the harness dest, and no `$GRAPHBAN_API_KEY`. `gban whoami`
    works. `gban fleet until --dry-run` did not, until the operator scraped
    `~/.grok/config.toml` `mcp_servers.gbfleet.env.GBFLEET_API_KEY`.

    Sabotage: skip the harness dest in `resolve_supervisor_key` and this fails."""
    config.save_session("refresh-token-MUST-NOT-BE-THE-KEY", user="alex@example.com")
    grok = home / "grok" / "config.toml"
    grok.parent.mkdir(parents=True)
    grok.write_text(
        '[mcp_servers.gbfleet]\ncommand = "gbfleet"\n'
        'args = ["mcp", "--repo", "/repo", "--project", "core"]\n'
        'env = { GBFLEET_API_KEY = "gb_sk_MINTED" }\nenabled = true\n'
    )
    seen = {}
    _stub_supervisor(monkeypatch, seen)
    assert main(["fleet", "ps"]) == 0
    assert seen["env"].get("GBFLEET_API_KEY") == "gb_sk_MINTED"
    assert "refresh-token-MUST-NOT-BE-THE-KEY" not in str(seen["env"].get("GBFLEET_API_KEY"))


def test_gban_fleet_uses_the_key_setup_stored_next_to_the_session(home, monkeypatch):
    """The dest lookup is the fallback for a machine that already ran setup. A new
    setup also writes `supervisor.json`, so a dest that later disappears still works."""
    config.save_session("refresh-token", user="alex@example.com")
    config.save_supervisor_key("core", "gb_sk_STORED")
    seen = {}
    _stub_supervisor(monkeypatch, seen)
    assert main(["fleet", "ps"]) == 0
    assert seen["env"].get("GBFLEET_API_KEY") == "gb_sk_STORED"


def test_gban_fleet_does_not_feed_the_login_session_to_the_supervisor(home, monkeypatch):
    """A refresh token is a different kind of credential. Mixing them is how
    `client.py` produces 'session expired' on a key that is working."""
    config.save_session("refresh-token", user="alex@example.com")
    seen = {}
    _stub_supervisor(monkeypatch, seen)
    assert main(["fleet", "ps"]) == 0
    assert not seen["env"].get("GBFLEET_API_KEY")
    assert doctor.resolve_supervisor_key("core") == ""


def test_a_caller_set_supervisor_key_still_wins_over_the_setup_key(home, monkeypatch):
    config.save_supervisor_key("core", "gb_sk_STORED")
    monkeypatch.setenv("GBFLEET_API_KEY", "gb_sk_THEIRS")
    seen = {}
    _stub_supervisor(monkeypatch, seen)
    main(["fleet", "ps"])
    assert seen["env"]["GBFLEET_API_KEY"] == "gb_sk_THEIRS"


def test_doctor_hands_the_setup_key_to_the_local_half_too(home, monkeypatch):
    """A doctor PASS on the local half that does not predict `gban fleet` is the
    same class of lie GRPH-782 was opened for."""
    config.save_supervisor_key("core", "gb_sk_MINTED")
    seen = {}
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: _Server())

    class Done:
        returncode, stdout, stderr = 0, "PASS", ""

    monkeypatch.setattr(
        "gban.doctor.subprocess.run",
        lambda argv, **kw: (seen.update(env=kw.get("env") or {}), Done())[1])
    main(["doctor"])
    assert seen["env"].get("GBFLEET_API_KEY") == "gb_sk_MINTED"


def test_both_commands_resolve_the_supervisor_key_the_same_way(home):
    """They disagreed about the environment once. Disagreeing about which key
    fills it is the same defect one step earlier."""
    import inspect

    from gban import cli as cli_mod

    for fn in (cli_mod.cmd_fleet, cli_mod.cmd_doctor):
        assert "resolve_supervisor_key" in inspect.getsource(fn), (
            f"{fn.__qualname__} finds the supervisor key some other way")


def test_resolve_supervisor_key_does_not_consult_the_session_file(home):
    config.save_session("refresh-token", user="alex@example.com")
    import inspect
    src = inspect.getsource(doctor.resolve_supervisor_key)
    assert "config.session" not in src
    assert doctor.resolve_supervisor_key("core") == ""


def test_both_launch_paths_go_through_one_function(home, monkeypatch):
    """They disagreed once, and the disagreement is what made the doctor's verdict a lie
    about what the next command would do. One function is what stops the next divergence."""
    import inspect

    from gban import cli as cli_mod

    for fn in (cli_mod.cmd_fleet, doctor.local):
        assert "child_environment" in inspect.getsource(fn), (
            f"{fn.__qualname__} builds the child's environment some other way")


# ---- finding a supervisor that PATH cannot see -----------------------------------------------

def _platform_gbfleet(binbase: Path) -> Path:
    """The filename pip actually drops beside the interpreter (GRPH-855 / GRPH-854)."""
    sibling = binbase / ("gbfleet.exe" if os.name == "nt" else "gbfleet")
    sibling.write_text("MZ" if os.name == "nt" else "#!/bin/sh\nexit 0\n")
    sibling.chmod(0o755)
    return sibling


def _platform_python(binbase: Path) -> str:
    return str(binbase / ("python.exe" if os.name == "nt" else "python"))


def test_a_sibling_gbfleet_is_found_when_path_cannot_see_it(home, monkeypatch, tmp_path):
    """MEASURED. `uv tool install "graphban-cli[fleet]"` puts gbfleet in the same `bin/` as
    gban and exposes only gban — uv deliberately exposes the requested package's executables
    and no others. `gban fleet` then said "gbfleet is not installed here" while gbfleet sat in
    the very environment it was running from. A plain `pip install` of both into one
    virtualenv has the same shape.

    Sabotage: go back to `shutil.which` alone and this fails."""
    binbase = tmp_path / "bin"
    binbase.mkdir()
    sibling = _platform_gbfleet(binbase)

    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr("sys.executable", _platform_python(binbase))
    assert doctor.find_supervisor() == str(sibling)


def test_path_still_wins_over_a_sibling(home, monkeypatch, tmp_path):
    """A supervisor the operator put on PATH deliberately is the one they meant. The sibling
    is a fallback for what PATH cannot see, not an override of it."""
    binbase = tmp_path / "bin"
    binbase.mkdir()
    (binbase / "gbfleet").write_text("#!/bin/sh\nexit 0\n")
    (binbase / "gbfleet").chmod(0o755)

    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/local/bin/gbfleet")
    monkeypatch.setattr("sys.executable", str(binbase / "python"))
    assert doctor.find_supervisor() == "/usr/local/bin/gbfleet"


def test_a_sibling_that_is_not_executable_is_not_a_supervisor(home, monkeypatch, tmp_path):
    binbase = tmp_path / "bin"
    binbase.mkdir()
    (binbase / "gbfleet").write_text("not a program\n")
    (binbase / "gbfleet").chmod(0o644)

    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr("sys.executable", str(binbase / "python"))
    assert doctor.find_supervisor() == ""


def test_a_sibling_gbfleet_exe_is_found_when_the_bare_name_is_not_executable(
    home, monkeypatch, tmp_path
):
    """MEASURED on Windows: `pip install graphban-cli[fleet]` drops `gbfleet.exe` into
    `Scripts\\` beside `gban.exe`, and the bare-name sibling check says "not installed"
    because the file is called `gbfleet.exe`, not `gbfleet`. The Unix hole is back in
    `.exe` clothing.

    Sabotage: the sibling check stays suffix-less and this fails — the `.exe` is there
    and executable but the lookup returns nothing."""
    binbase = tmp_path / "Scripts"
    binbase.mkdir()
    bare = binbase / "gbfleet"
    bare.write_text("not a real binary\n")
    bare.chmod(0o644)
    exe = binbase / "gbfleet.exe"
    exe.write_text("MZ-fake\n")
    exe.chmod(0o755)

    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr("sys.executable", str(binbase / "python.exe"))
    assert doctor.find_supervisor() == str(exe)


def test_the_install_it_names_is_one_that_exists(home, monkeypatch, capsys):
    """It said `uv pip install graphban-fleet` until somebody ran it. Neither package is on
    PyPI, so that 404s — a tool whose remedy does not work spends the reader's trust before
    it spends their time.

    Sabotage: name a PyPI install again and this fails."""
    monkeypatch.setattr("gban.cli.doctor_mod.find_supervisor", lambda: "")
    assert main(["fleet", "ps"]) == EXIT_NO_SUPERVISOR
    err = capsys.readouterr().err
    assert doctor.INSTALL_SUPERVISOR in err
    assert "uv pip install graphban-fleet" not in err, "that package name has never existed"


def test_the_doctor_names_the_same_install(home, monkeypatch):
    monkeypatch.setattr("gban.doctor.find_supervisor", lambda: "")
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: _Server())
    lines, _ = doctor.run("http://gb.invalid", "core", "", repo=home)
    local = [l for l in lines if l["side"] == "local"][0]
    assert doctor.INSTALL_SUPERVISOR in local["detail"]
    assert "uv pip install graphban-fleet" not in local["detail"]


def test_gban_fleet_runs_a_sibling_supervisor_too(home, monkeypatch, tmp_path):
    """Not just `doctor`. The two used to disagree about the environment they hand the child
    (GRPH-782); disagreeing about whether the child EXISTS is the same defect one step
    earlier, and `gban fleet` is the command a person actually runs.

    Sabotage: point cmd_fleet back at `shutil.which` and this fails."""
    binbase = tmp_path / "bin"
    binbase.mkdir()
    sibling = _platform_gbfleet(binbase)

    seen = {}
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr("gban.cli.shutil.which", lambda name: None)
    monkeypatch.setattr("sys.executable", _platform_python(binbase))

    class Done:
        returncode = 0

    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv), Done())[1])
    assert main(["fleet", "ps"]) == 0
    assert seen["argv"][0] == str(sibling), "it did not reach the supervisor beside it"


def test_both_commands_find_the_supervisor_the_same_way(home):
    """One lookup, or they drift — which is what GRPH-782 was."""
    import inspect

    from gban import cli as cli_mod

    for fn in (cli_mod.cmd_fleet, doctor.local):
        assert "find_supervisor" in inspect.getsource(fn), (
            f"{fn.__qualname__} looks for gbfleet some other way")


# ---- offering to install the supervisor, never doing it uninvited -----------------------------

class _Tty:
    """Stdin that claims to be a terminal, so the guard below is not what is under test."""

    def isatty(self) -> bool:
        return True


def test_it_never_installs_without_being_asked(home, monkeypatch, capsys):
    """THE INVARIANT. Installing software is not a side effect anybody should get from
    `gban fleet ps` — it writes outside this program and a person who typed a read-only
    command did not consent to it.

    Sabotage: install on a bare return and this fails."""
    ran = []
    monkeypatch.setattr("sys.stdin", _Tty())
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr("gban.doctor.subprocess.run", lambda *a, **kw: ran.append(a))
    monkeypatch.setattr("builtins.input", lambda *_: "")   # a bare return is not a yes

    assert doctor.offer_to_install() is False
    assert ran == [], "it installed without an explicit yes"


def test_a_yes_runs_the_install_and_reports_what_it_found(home, monkeypatch):
    ran = []

    class Done:
        returncode = 0

    monkeypatch.setattr("sys.stdin", _Tty())
    monkeypatch.setattr("gban.doctor.shutil.which",
                        lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.setattr("gban.doctor.subprocess.run",
                        lambda argv, **kw: (ran.append(argv), Done())[1])
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    monkeypatch.setattr("gban.doctor.find_supervisor", lambda: "/usr/bin/gbfleet")

    assert doctor.offer_to_install() is True
    assert ran == [["uv", "tool", "install", "graphban-fleet"]]


def test_a_failed_install_is_reported_and_not_papered_over(home, monkeypatch, capsys):
    """Returning True after a failed install would send the caller to look for a binary that
    is not there, and the second error would describe the wrong thing."""
    class Died:
        returncode = 2

    monkeypatch.setattr("sys.stdin", _Tty())
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr("gban.doctor.subprocess.run", lambda *a, **kw: Died())
    monkeypatch.setattr("builtins.input", lambda *_: "y")

    assert doctor.offer_to_install() is False
    assert "install failed" in capsys.readouterr().err


def test_it_does_not_prompt_where_nobody_can_answer(home, monkeypatch):
    """A prompt in a script is a hang, and a hang is worse than the error it replaced."""
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr("builtins.input",
                        lambda *_: pytest.fail("it prompted with no terminal"))
    assert doctor.offer_to_install() is False


def test_no_uv_means_no_offer(home, monkeypatch):
    """The offer names one installer. Without it there is nothing to offer, and the caller's
    message is the whole answer."""
    monkeypatch.setattr("sys.stdin", _Tty())
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr("builtins.input",
                        lambda *_: pytest.fail("it offered an installer it does not have"))
    assert doctor.offer_to_install() is False


def test_gban_fleet_runs_the_command_after_a_successful_install(home, monkeypatch):
    """The point of asking at all: the person typed `gban fleet ps`, and after saying yes
    they should get `ps` — not a second error telling them to type it again."""
    seen = {}

    class Done:
        returncode = 0

    calls = iter(["", "/usr/bin/gbfleet"])   # missing, then present after the install
    monkeypatch.setattr("gban.cli.doctor_mod.find_supervisor", lambda: next(calls))
    monkeypatch.setattr("gban.cli.doctor_mod.offer_to_install", lambda: True)
    monkeypatch.setattr("gban.cli.subprocess.run",
                        lambda argv, **kw: (seen.update(argv=argv), Done())[1])

    assert main(["fleet", "ps"]) == 0
    assert seen["argv"][0] == "/usr/bin/gbfleet"


def test_a_declined_offer_still_prints_the_command(home, monkeypatch, capsys):
    monkeypatch.setattr("gban.cli.doctor_mod.find_supervisor", lambda: "")
    monkeypatch.setattr("gban.cli.doctor_mod.offer_to_install", lambda: False)
    assert main(["fleet", "ps"]) == EXIT_NO_SUPERVISOR
    assert doctor.INSTALL_SUPERVISOR in capsys.readouterr().err


# ---- gitignore (the call, not only check()) ---------------------------------------------------

def _git_init(repo):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo),
                    "-c", "user.email=t@e.invalid", "-c", "user.name=T",
                    "commit", "--allow-empty", "-qm", "init"],
                   check=True, capture_output=True)


def test_doctor_fails_an_unignored_credential_file(home, monkeypatch, tmp_path):
    """THE CALL. A correct `leaking()` that doctor.run never consults is a green
    doctor over a committable `.mcp.json`."""
    repo = tmp_path / "repo"
    _git_init(repo)
    (repo / ".mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
    monkeypatch.setattr(doctor, "authenticated", lambda url: _Server())
    monkeypatch.setattr(doctor, "find_supervisor", lambda: "")

    lines, code = doctor.run("http://gb.invalid", "core", "", repo=repo)

    assert code == 1
    gitignore_lines = [l for l in lines if l["name"] == "gitignore"]
    assert gitignore_lines and gitignore_lines[0]["status"] == "FAIL"
    assert ".mcp.json" in gitignore_lines[0]["detail"]


def test_doctor_passes_when_the_paths_are_ignored(home, monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    _git_init(repo)
    gitignore.ensure(repo)
    (repo / ".mcp.json").write_text('{"mcpServers": {"graphban": {}}}\n', encoding="utf-8")
    monkeypatch.setattr(doctor, "authenticated", lambda url: _Server())
    monkeypatch.setattr(doctor, "find_supervisor", lambda: "")

    lines, code = doctor.run("http://gb.invalid", "core", "", repo=repo)

    assert code == 0
    gitignore_lines = [l for l in lines if l["name"] == "gitignore"]
    assert gitignore_lines and gitignore_lines[0]["status"] == "PASS"


def test_doctor_does_not_treat_a_missing_pattern_as_a_clean_pass(home, monkeypatch, tmp_path):
    """Absence of the files is not 'safe'. UNKNOWN, not PASS, and not FAIL — nothing
    is leaking yet, but nobody has looked in the way that would stop a later spawn."""
    repo = tmp_path / "repo"
    _git_init(repo)
    monkeypatch.setattr(doctor, "authenticated", lambda url: _Server())
    monkeypatch.setattr(doctor, "find_supervisor", lambda: "")

    lines, code = doctor.run("http://gb.invalid", "core", "", repo=repo)

    assert code == 0
    gitignore_lines = [l for l in lines if l["name"] == "gitignore"]
    assert gitignore_lines and gitignore_lines[0]["status"] == "UNKNOWN"
    assert "gban setup" in gitignore_lines[0]["detail"]


def test_doctor_fails_a_tracked_credential_even_when_gitignore_names_it(
        home, monkeypatch, tmp_path):
    """gitignore does not untrack. A pattern next to a file already in the index is
    how a key keeps shipping after somebody 'fixed' it."""
    repo = tmp_path / "repo"
    _git_init(repo)
    (repo / ".mcp.json").write_text("{}\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".mcp.json\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-f", ".mcp.json", ".gitignore"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo),
                    "-c", "user.email=t@e.invalid", "-c", "user.name=T",
                    "commit", "-qm", "key"], check=True, capture_output=True)
    monkeypatch.setattr(doctor, "authenticated", lambda url: _Server())
    monkeypatch.setattr(doctor, "find_supervisor", lambda: "")

    lines, code = doctor.run("http://gb.invalid", "core", "", repo=repo)

    assert code == 1
    detail = " ".join(l["detail"] for l in lines if l["name"] == "gitignore")
    assert "git tracks" in detail and ".mcp.json" in detail
    assert "git rm --cached" in detail


def test_resolve_prefers_a_key_that_can_supervise_and_says_why_none_can(home, monkeypatch):
    """GRPH-1346. Sabotage: drop the `can_supervise` loop and the first key wins."""
    monkeypatch.setenv(config.API_KEY_ENV, "gb_sk_NOPLANNER")
    config.save_supervisor_key("core", "gb_sk_PLANNER")
    verdicts = {"gb_sk_NOPLANNER": False, "gb_sk_PLANNER": True}
    monkeypatch.setattr(doctor, "can_supervise", lambda url, key, timeout=5.0: verdicts[key])
    assert doctor.resolve_supervisor_key("core", url="http://x") == "gb_sk_PLANNER"
    assert doctor.resolve_supervisor_key("core") == "gb_sk_NOPLANNER"
    assert doctor.supervisor_key_verdict("core", "http://x") == ""

    verdicts["gb_sk_PLANNER"] = False
    assert doctor.resolve_supervisor_key("core", url="http://x") == "gb_sk_NOPLANNER"
    why = doctor.supervisor_key_verdict("core", "http://x")
    assert "no key can supervise" in why and "GRAPHBAN_API_KEY" in why
    assert "gb_sk_" not in why


def test_can_supervise_posts_a_validating_probe_and_reads_only_403_and_404(monkeypatch):
    """GRPH-1346 bounce. `{"kind": "probe"}` is 422 at the real route for every key, and
    "not 403" read as "can supervise". The body now names an item no key resolves, so 404 is
    the pass; 422 (the check did not run) is None, not True. The real route's answers to this
    body are pinned in `backend/tests/test_fleet_observations.py`."""
    import io
    import urllib.error
    import urllib.request

    sent: list = []
    answer = {"code": 404}

    def fake_urlopen(req, timeout=None):
        sent.append(json.loads(req.data))
        raise urllib.error.HTTPError(req.full_url, answer["code"], "x", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert doctor.can_supervise("http://gb.invalid", "gb_sk_X") is True
    assert sent[-1] == doctor.PROBE_BODY and sent[-1]["item_id"] and sent[-1]["kind"]
    for code, want in ((403, False), (401, False), (422, None), (500, None)):
        answer["code"] = code
        assert doctor.can_supervise("http://gb.invalid", "gb_sk_X") is want, code
    assert doctor.can_supervise("file:///etc/passwd", "gb_sk_X") is None


def test_doctor_fails_when_the_graphban_entry_is_gone_from_claude_json(home, monkeypatch):
    """gban setup wrote the entry; removing it must not leave doctor all-PASS."""
    monkeypatch.setattr(doctor, "authenticated", lambda url: _Server())
    monkeypatch.setattr(doctor, "find_supervisor", lambda: "")
    cfg = home / "claude.json"
    cfg.write_text(json.dumps({"projects": {str(home.resolve()): {
        "mcpServers": {"graphban": {"command": "x"}}}}}), encoding="utf-8")
    lines, code = doctor.run("http://gb.invalid", "core", "", repo=home)
    assert [l["status"] for l in lines if l["name"] == "claude mcp"] == ["PASS"]

    cfg.write_text(json.dumps({"projects": {str(home.resolve()): {"mcpServers": {}}}}),
                   encoding="utf-8")
    lines, code = doctor.run("http://gb.invalid", "core", "", repo=home)
    found = [l for l in lines if l["name"] == "claude mcp"]
    assert code == 1 and found[0]["status"] == "FAIL"
    assert str(cfg) in found[0]["detail"]


# ---- GRPH-1640: the HTTPS address -------------------------------------------------------------

class _HttpsServer(_Server):
    def __init__(self, https=None, https_error=None):
        super().__init__()
        self.https, self.https_error = https, https_error

    def call(self, method, path, body=None):
        if path == "/api/https":
            if self.https_error is not None:
                raise self.https_error
            return self.https
        return super().call(method, path, body)


def test_doctor_prints_the_https_address_for_an_http_url(home, monkeypatch):
    server = _HttpsServer(https={"https_url": "https://gb.local:8443"})
    lines, _ = _lines(monkeypatch, server, home)
    https = [l for l in lines if l["name"] == "https"]
    assert len(https) == 1 and https[0]["status"] == doctor.PASS
    assert "https://gb.local:8443" in https[0]["detail"]
    assert "keep working while http stays on" in https[0]["detail"]


def test_doctor_says_cant_tell_when_the_https_status_call_fails(home, monkeypatch):
    server = _HttpsServer(https_error=Unreachable("connection refused"))
    lines, _ = _lines(monkeypatch, server, home)
    https = [l for l in lines if l["name"] == "https"]
    assert https[0]["status"] == doctor.UNKNOWN
    assert "can't tell" in https[0]["detail"]
    assert "no HTTPS" not in https[0]["detail"]


# The shape tls_ca.status() returns today: no `https_url`. The box may well serve HTTPS
# (the box CA listener on WEB_HTTPS_PORT), so the answer is "can't tell", never "no HTTPS".
_REAL_SHAPED_STATUS = {
    "tier": "box-ca", "ready": True,
    "names": [{"name": "gb.local", "source": "auto", "origin": "hostname"}],
    "outside_constraints": [], "max_names": 32, "covered_names": ["gb.local"],
    "leaf_not_after": "2027-01-01T00:00:00+00:00", "ca_not_after": "2036-01-01T00:00:00+00:00",
    "ca_certificate_path": "/api/https/ca.crt",
}


def test_doctor_says_cant_tell_when_the_status_has_no_https_address(home, monkeypatch):
    server = _HttpsServer(https=_REAL_SHAPED_STATUS)
    lines, _ = _lines(monkeypatch, server, home)
    https = [l for l in lines if l["name"] == "https"]
    assert len(https) == 1 and https[0]["status"] == doctor.UNKNOWN
    assert "can't tell" in https[0]["detail"]
    assert "no HTTPS" not in https[0]["detail"]


def test_doctor_says_cant_tell_when_the_https_status_is_refused(home, monkeypatch):
    server = _HttpsServer(https_error=Refused(404, "not found"))
    lines, _ = _lines(monkeypatch, server, home)
    https = [l for l in lines if l["name"] == "https"]
    assert https[0]["status"] == doctor.UNKNOWN and "can't tell" in https[0]["detail"]


def test_doctor_has_no_https_line_for_an_https_server_url(home, monkeypatch):
    server = _HttpsServer(https={"https_url": "https://gb.local:8443"})
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: server)
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: None)
    lines, _ = doctor.run("https://gb.invalid", "core", "", repo=home)
    assert not [l for l in lines if l["name"] == "https"]


# ---- the stored supervisor key (GRPH-1317) ----------------------------------------------------

class _KeyContext:
    """`Client(url, api_key=...)` answering get_context per key, as the server does."""

    contexts: dict = {}
    asked: list = []

    def __init__(self, url, api_key=None, **kw):
        self.key = api_key

    def call(self, method, path, body=None):
        _KeyContext.asked.append(body["params"]["arguments"]["project_id"])
        ctx = _KeyContext.contexts[self.key]
        return {"result": {"content": [{"text": json.dumps(ctx)}]}}


def _with_stored(monkeypatch, home, *, stored: dict, contexts: dict, repo_project: str = ""):
    for project, key in stored.items():
        config.save_supervisor_key(project, key)
    if repo_project:
        (home / ".mcp.json").write_text(json.dumps({"mcpServers": {"gbfleet": {
            "command": "gbfleet",
            "args": ["mcp", "--repo", str(home), "--project", repo_project]}}}))
    _KeyContext.contexts, _KeyContext.asked = contexts, []
    monkeypatch.setattr("gban.doctor.Client", _KeyContext)
    lines, _code = _lines(monkeypatch, _Server(), home)
    return [l for l in lines if l["name"] == "stored key"]


def test_doctor_names_the_repositorys_stored_key_project_and_planner_without_the_key(
        home, monkeypatch):
    """In the rules repo the login default is `core`; the repository's own gbfleet entry
    names `rules`, and that is the key `gban fleet until --project rules` will use."""
    good = "gb_sk_rulesgood"
    lines = _with_stored(monkeypatch, home, stored={"rules": good},
                         contexts={good: {"key_project_id": "rules",
                                          "eligible_roles": ["planner", "worker"]}},
                         repo_project="rules")
    [line] = lines
    assert line["status"] == "PASS", line
    assert "rules (this repository's project)" in line["detail"]
    assert "scoped to rules" in line["detail"] and "planner yes" in line["detail"]
    assert good not in json.dumps(lines), "the key itself was printed"
    assert _KeyContext.asked == ["rules"]


def test_doctor_fails_a_stored_key_without_planner_or_scope(home, monkeypatch):
    worker, unscoped = "gb_sk_workeronly", "gb_sk_unscoped"
    lines = _with_stored(
        monkeypatch, home, stored={"rules": worker, "core": unscoped},
        contexts={worker: {"key_project_id": "rules", "eligible_roles": ["worker"]},
                  unscoped: {"key_project_id": None,
                             "eligible_roles": ["planner", "worker"]}},
        repo_project="rules")
    by = {l["detail"].split(" ")[0]: l for l in lines}
    assert by["rules"]["status"] == "FAIL" and "planner NO" in by["rules"]["detail"]
    assert by["core"]["status"] == "FAIL" and "unscoped" in by["core"]["detail"]
    assert "the login default" in by["core"]["detail"]
    assert worker not in json.dumps(lines) and unscoped not in json.dumps(lines)


def test_supervisor_verdict_matches_the_observations_gate():
    """PASS only for a project key with planner, or a fleet-wave key with planner.
    An unscoped key that can write fails with the route's sentence. A get_context
    that omits the fields is UNKNOWN, not a pass.

    Sabotage: return PASS when `eligible_roles` is missing. The last assertion goes red.
    """
    unscoped = {"eligible_roles": ["planner", "worker"], "key_project_id": None,
                "fleet_wave": None, "writable_projects": ["rules"]}
    status, why = doctor.supervisor_verdict(unscoped, "rules")
    assert status == "FAIL"
    assert "spans several projects" in why
    assert why.endswith(doctor.OBSERVATIONS_REFUSAL)

    wave = {"eligible_roles": ["planner"], "key_project_id": None, "fleet_wave": "wave-1"}
    assert doctor.supervisor_verdict(wave, "rules")[0] == "PASS"

    scoped = {"eligible_roles": ["planner", "worker"], "key_project_id": "rules",
              "fleet_wave": None}
    assert doctor.supervisor_verdict(scoped, "rules")[0] == "PASS"

    worker = {"eligible_roles": ["worker"], "key_project_id": "rules", "fleet_wave": None}
    assert doctor.supervisor_verdict(worker, "rules")[0] == "FAIL"

    missing = {"key_project_id": "rules", "writable_projects": ["rules"]}
    assert doctor.supervisor_verdict(missing, "rules")[0] == "UNKNOWN"


def test_doctor_passes_a_fleet_wave_key_and_quotes_the_refusal_for_an_unscoped_one(
        home, monkeypatch):
    """GRPH-1300. Doctor used to FAIL every unscoped key, including a fleet-wave key the
    observations route accepts, and the refusal was a paraphrase. The unscoped key fails
    with the route's sentence; the wave key passes. Neither key is printed."""
    wave, bare = "gb_sk_wavekey", "gb_sk_barekey"
    lines = _with_stored(
        monkeypatch, home, stored={"rules": wave, "core": bare},
        contexts={
            wave: {"key_project_id": None, "eligible_roles": ["planner", "worker"],
                   "fleet_wave": "wave-1"},
            bare: {"key_project_id": None, "eligible_roles": ["planner", "worker"],
                   "fleet_wave": None},
        },
        repo_project="rules")
    by = {l["detail"].split(" ")[0]: l for l in lines}
    assert by["rules"]["status"] == "PASS", by["rules"]
    assert "fleet-wave" in by["rules"]["detail"]
    assert by["core"]["status"] == "FAIL"
    assert doctor.OBSERVATIONS_REFUSAL in by["core"]["detail"]
    assert wave not in json.dumps(lines) and bare not in json.dumps(lines)


def test_doctor_says_when_the_repositorys_project_has_no_stored_key(home, monkeypatch):
    lines = _with_stored(monkeypatch, home, stored={}, contexts={}, repo_project="rules")
    [line] = lines
    assert line["status"] == "UNKNOWN"
    assert "no supervisor key stored" in line["detail"]
    assert "gban setup --project rules" in line["detail"]


# ---- GRPH-2687: doctor checks the directory's project, and says which -----------------------

def test_doctor_checks_the_directory_project_over_the_stored_default(home, tmp_path, monkeypatch, capsys):
    """Standing in repository B with stored default A, doctor checks B and says why.

    Sabotage: have `cmd_doctor` read `config.resolve(... "project")` again and this fails —
    the doctor certifies A while the person is working in B."""
    from gban import cli as cli_mod

    config.save_settings(url="http://gb.invalid", project="agentledger")
    monkeypatch.setattr(cli_mod, "_cwd_project", lambda args, configured, client=None: "super-arc")
    seen = {}
    monkeypatch.setattr(cli_mod.doctor_mod, "run",
                        lambda url, project, key: (seen.setdefault("project", project), ([], 0))[1])
    monkeypatch.setattr(cli_mod.doctor_mod, "resolve_supervisor_key", lambda *a, **k: "")
    monkeypatch.setattr(cli_mod, "_poll", lambda args: None)
    assert main(["--json", "doctor", "--no-report"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert seen["project"] == "super-arc"
    first = payload["lines"][0]
    assert first["name"] == "project" and first["detail"] == "super-arc (from this directory)"


def test_doctor_outside_any_checkout_names_the_stored_default(home, monkeypatch, capsys):
    from gban import cli as cli_mod

    config.save_settings(url="http://gb.invalid", project="agentledger")
    monkeypatch.setattr(cli_mod, "_cwd_project", lambda args, configured, client=None: "")
    monkeypatch.setattr(cli_mod.doctor_mod, "run", lambda *a, **k: ([], 0))
    monkeypatch.setattr(cli_mod.doctor_mod, "resolve_supervisor_key", lambda *a, **k: "")
    monkeypatch.setattr(cli_mod, "_poll", lambda args: None)
    assert main(["--json", "doctor", "--no-report"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "agentledger (the stored default" in payload["lines"][0]["detail"]


# ---- GRPH-3095: the default view counts passes and lists this repository's trouble ------------

_REPORT = """gbfleet 1.0 doctor
built from abc

  [PASS   ] host platform — posix
  [UNKNOWN] adapter — none named
            pass --adapter to check the vendor you intend to run
  [PASS   ] repository
  [FAIL   ] fleet service (mine) — installed and NOT running (exit 3)
            read the logs
  [FAIL   ] fleet service (theirs) — installed and NOT running (exit 3)
            read the logs
  [FAIL   ] fleet service (other) — mine: not loaded
            `gbfleet service install --name other` again

  2 ok, 3 failed, 1 unknown
  unknown is not ok: these were not checked, not checked and found fine
"""


def _unit(home, name, repo):
    unit = home / ".config" / "systemd" / "user" / f"gbfleet-{name}.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(f"[Service]\nWorkingDirectory={repo}\n")


def _doctor_cli(home, monkeypatch, capsys, report, code, *argv):
    class Done:
        returncode, stdout, stderr = code, report, ""

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows reads USERPROFILE, not HOME
    monkeypatch.setattr("gban.doctor.shutil.which", lambda name: "/usr/bin/gbfleet")
    monkeypatch.setattr("gban.doctor.subprocess.run", lambda *a, **kw: Done())
    monkeypatch.setattr("gban.doctor.authenticated", lambda url: _Server())
    monkeypatch.setattr("gban.doctor.gitignore.check", lambda repo: [])
    got = main(["doctor", "--no-report", *argv])
    return got, capsys.readouterr().out


def test_doctor_lists_only_this_repositorys_services_and_counts_the_rest(
        home, monkeypatch, capsys):
    _unit(home, "mine", home)
    _unit(home, "theirs", "/srv/elsewhere")
    _unit(home, "other", "/srv/elsewhere-too")
    code, out = _doctor_cli(home, monkeypatch, capsys, _REPORT, 1)
    assert code == 1
    assert "fleet service (mine)" in out
    assert "theirs" not in out and "(other)" not in out
    assert "Failing fleet services in other repositories: 2" in out
    assert "host platform" not in out and "none named" not in out
    assert out.index("Needs attention") < out.index("passed")
    assert "  gban doctor --no-report --verbose  # list every check" in out


def test_doctor_verbose_shows_the_embedded_report_in_full(home, monkeypatch, capsys):
    _unit(home, "theirs", "/srv/elsewhere")
    _, out = _doctor_cli(home, monkeypatch, capsys, _REPORT, 1, "--verbose")
    for row in _REPORT.splitlines():
        assert row.rstrip() in out


def test_doctor_with_no_failures_is_at_most_15_lines(home, monkeypatch, capsys):
    report = "".join(f"  [UNKNOWN] check {i} — {'could not ask ' * 20}\n" for i in range(12))
    code, out = _doctor_cli(home, monkeypatch, capsys, report, 0)
    assert code == 0
    assert len(out.strip().splitlines()) <= 15, out
    assert "not checked" in out.splitlines()[0] and "Everything is fine" not in out


def test_doctor_prints_a_named_fix_once_on_its_own_line(home, monkeypatch, capsys):
    _unit(home, "other", home)
    _, out = _doctor_cli(home, monkeypatch, capsys, _REPORT, 1)
    assert "  gbfleet service install --name other  # again" in out
    assert out.count("gbfleet service install --name other") == 1


def test_doctor_does_not_hide_a_failed_report_it_cannot_read(home, monkeypatch, capsys):
    code, out = _doctor_cli(home, monkeypatch, capsys, "Traceback\nboom\n", 2)
    assert code == 1
    assert "`gbfleet doctor` failed: boom" in out
