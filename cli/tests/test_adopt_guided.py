"""`gban adopt` on a terminal is a guided trial (GRPH-2436).

With stdin and stdout on a terminal and nothing set up, `gban adopt` alone offers to install a
server, pairs this computer, plans, and asks before it applies. A yes runs exactly what
`--apply` runs; a no writes nothing. Without a terminal, or with `--json`, nothing is asked.
"""
from __future__ import annotations

import json
import re

import pytest

from gban import adopt, cli as cli_mod, config, server as server_mod
from gban.client import NoSession, Unreachable

from test_adopt import URL, _tree, fresh, world  # noqa: F401


@pytest.fixture()
def guided(fresh, monkeypatch, capsys):
    """`fresh`, with no server configured, no local install, no session, and a fake terminal.

    `answers` feeds `input()`; `asked` records every [y/N] question; `installs` every in-process
    `gban server install`; `pairs` every pairing started."""
    monkeypatch.delenv(config.URL_ENV, raising=False)
    server = fresh["server"]
    state = {"answers": [], "asked": [], "installs": [], "pairs": [], "approve": True,
             "install": None}

    def authenticated(url, act=""):
        if not config.session().get("refresh_token"):
            raise NoSession("no stored session", act=act)
        assert url == URL
        return server

    monkeypatch.setattr(cli_mod, "authenticated", authenticated)

    def fake_input(prompt=""):
        state["asked"].append(capsys.readouterr().err.strip().splitlines()[-1])
        if not state["answers"]:
            raise AssertionError("asked a question nobody expected")
        return state["answers"].pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(server_mod, "installed_url", lambda: "")
    # No port here is held unless a test says so: this computer's own ports are not the test's.
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: True)

    def install(opts, say=lambda t: None, hand_off=True):
        state["installs"].append({"hand_off": hand_off})
        if state["install"] is not None:
            raise state["install"]
        say("healthy at " + URL)
        return server_mod.Result(code=0, web_url=URL, version="v1", root="/x", bind="127.0.0.1")

    monkeypatch.setattr(server_mod, "install", install)
    monkeypatch.setattr(cli_mod, "pair_start", lambda url: state["pairs"].append(url) or {
        "user_code": "ABCD-EFGH", "device_code": "dev", "expires_in": 600, "interval": 0})
    monkeypatch.setattr(cli_mod, "pair_poll", lambda url, dev, **_k: (
        {"status": "approved", "refresh_token": "rt", "email": "a@e.invalid"}
        if state["approve"] else {"status": "pending"}))
    monkeypatch.setattr(cli_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli_mod, "_terminal", lambda: True)
    return {**fresh, "state": state}


def _gban(*argv: str) -> int:
    return cli_mod.main([*argv[:argv.index("adopt")], "adopt", "--no-report",
                         *argv[argv.index("adopt") + 1:]])


_STAMP = re.compile(r"\d{8}T\d{6}Z(-\d+)?|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _manifest(repo) -> dict:
    [path] = adopt.manifests(repo)
    return json.loads(_STAMP.sub("<t>", path.read_text()))


def test_guided_asks_to_install_pairs_asks_to_apply_and_yes_is_exactly_apply(guided, capsys,
                                                                              monkeypatch):
    repo, server, state = guided["repo"], guided["server"], guided["state"]
    state["answers"] = ["y", "y"]

    assert _gban("adopt") == 0

    assert state["asked"] == ["gban: Install a Graphban server on this computer now? [y/N]",
                              "gban: Apply these changes? [y/N]"]
    assert state["installs"] == [{"hand_off": False}]  # the install never hands back to adopt
    assert state["pairs"] == [URL]
    assert config.settings().get("url") == URL
    guided_writes, guided_minted = list(server.writes), list(server.minted)
    guided_manifest = _manifest(repo)
    assert guided_manifest["state"] == "applied"
    assert guided_writes[0] == ("create-project", {"name": "repo"})

    # Undo it, reset the server to empty, and run the plain `--apply` without a terminal:
    # the same manifest and the same server calls, in the same order.
    assert cli_mod.main(["--server", URL, "adopt", "--undo", "--apply"]) == 0
    server.listing, server.projects, server.writes, server.minted = [], set(), [], []
    server.issued, server.by_id, server.key_project = set(), {}, {}
    capsys.readouterr()
    state["asked"].clear()
    monkeypatch.setattr(cli_mod, "_terminal", lambda: False)

    assert cli_mod.main(["--json", "--server", URL, "adopt", "--no-report", "--apply"]) == 0

    assert state["asked"] == [] and len(state["installs"]) == 1
    assert server.writes == guided_writes
    assert server.minted == guided_minted
    assert _manifest(repo) == guided_manifest


def test_a_no_to_apply_writes_nothing(guided, capsys):
    repo, home, server, state = guided["repo"], guided["home"], guided["server"], guided["state"]
    before = _tree(repo, home)
    state["answers"] = ["y", "n"]

    assert _gban("adopt") == 0

    assert len(state["asked"]) == 2
    assert server.writes == [] and server.minted == [] and server.listing == []
    assert adopt.manifests(repo) == []
    assert _tree(repo, home) == before
    out = capsys.readouterr()
    assert "nothing was applied and nothing written" in out.err
    # The command it names is the one that applies the plan just shown (GRPH-3094).
    assert "  gban adopt --no-report --apply  # apply this plan" in out.err


def test_a_no_to_install_runs_nothing_and_prints_the_command(guided, capsys):
    repo, home, state = guided["repo"], guided["home"], guided["state"]
    before = _tree(repo, home)
    state["answers"] = [""]

    assert _gban("adopt") == 0

    assert state["installs"] == [] and state["pairs"] == []
    assert _tree(repo, home) == before
    assert "  gban server install  # " in capsys.readouterr().err
    assert config.settings().get("url") is None


@pytest.mark.parametrize("failure", [
    server_mod.Stop("not set up: nobody signed up within 15 minutes", code=1),
    RuntimeError("docker went away"),
])
def test_an_install_that_does_not_finish_stops_with_its_message_and_writes_nothing(
        guided, capsys, failure):
    repo, home, server, state = guided["repo"], guided["home"], guided["server"], guided["state"]
    before = _tree(repo, home)
    state["answers"] = ["y"]
    state["install"] = failure

    assert _gban("adopt") != 0

    err = capsys.readouterr().err
    assert str(failure) in err and "adopt stopped" in err and "  gban adopt  # again" in err
    assert len(state["asked"]) == 1 and state["pairs"] == []
    assert server.writes == [] and adopt.manifests(repo) == []
    assert _tree(repo, home) == before


def test_a_pairing_that_is_not_approved_stops_with_nothing_written(guided, capsys,
                                                                   monkeypatch):
    repo, home, server, state = guided["repo"], guided["home"], guided["server"], guided["state"]
    before = _tree(repo, home)
    state["answers"] = ["y"]
    state["approve"] = False
    ticks = iter(range(0, 10_000, 100))
    monkeypatch.setattr(cli_mod.time, "monotonic", lambda: next(ticks))

    assert _gban("adopt") == cli_mod.EXIT_REFUSED

    assert "the sign-in was not approved" in capsys.readouterr().err
    assert server.writes == [] and adopt.manifests(repo) == []
    assert _tree(repo, home) == before


def test_a_server_installed_here_is_used_without_asking_to_install(guided, monkeypatch, capsys):
    state = guided["state"]
    monkeypatch.setattr(server_mod, "installed_url", lambda: URL)
    state["answers"] = ["n"]

    assert _gban("adopt") == 0

    assert state["installs"] == []
    assert state["asked"] == ["gban: Apply these changes? [y/N]"]


def test_a_configured_server_that_is_unreachable_stops_and_installs_nothing(guided, capsys,
                                                                            monkeypatch):
    repo, state = guided["repo"], guided["state"]

    def down(url, act=""):
        raise Unreachable(f"could not reach {url}: connection refused")

    monkeypatch.setattr(cli_mod, "authenticated", down)

    assert _gban("--server", "http://down.invalid", "adopt") == cli_mod.EXIT_UNREACHABLE

    err = capsys.readouterr().err
    assert "http://down.invalid" in err and "connection refused" in err
    assert state["asked"] == [] and state["installs"] == []
    assert adopt.manifests(repo) == []


def test_without_a_terminal_nothing_is_asked(guided, capsys, monkeypatch):
    repo, home, server, state = guided["repo"], guided["home"], guided["server"], guided["state"]
    config.save_session("rt", user="a@e.invalid")
    before = _tree(repo, home)
    monkeypatch.setattr(cli_mod, "_terminal", lambda: False)

    assert _gban("--server", URL, "adopt", "--verbose") == 0  # the plan only, as before

    assert state["asked"] == [] and state["installs"] == []
    assert server.writes == [] and _tree(repo, home) == before
    assert "dry run, nothing written" in capsys.readouterr().out

    # No server and no terminal: the plain refusal, no offer to install.
    with pytest.raises(SystemExit):
        _gban("adopt")
    assert state["asked"] == [] and state["installs"] == []

    # --apply applies without a prompt.
    assert _gban("--server", URL, "adopt", "--apply") == 0
    assert state["asked"] == [] and adopt.manifests(repo)


def test_json_never_prompts_even_on_a_terminal(guided, capsys):
    state = guided["state"]
    config.save_session("rt", user="a@e.invalid")

    assert _gban("--json", "--server", URL, "adopt") == 0

    assert state["asked"] == []
    assert json.loads(capsys.readouterr().out)["applied"] is False


def test_yes_answers_every_question_without_a_terminal(guided, capsys, monkeypatch):
    repo, state = guided["repo"], guided["state"]
    monkeypatch.setattr(cli_mod, "_terminal", lambda: False)

    assert _gban("--json", "adopt", "--yes") == 0

    assert state["asked"] == [] and state["installs"] == [{"hand_off": False}]
    out = json.loads(capsys.readouterr().out)  # one document: the apply's
    assert out["applied"] is True and out["project_created"] is True
    assert _manifest(repo)["state"] == "applied"


def test_the_install_summary_from_adopt_names_no_next_step():
    res = server_mod.Result(web_url=URL, version="v1", root="/x", bind="127.0.0.1")
    assert "next:" in server_mod.summary(res, server_mod.Options())
    assert "next:" not in server_mod.summary(res, server_mod.Options(), next_step=False)


# ---- a default port is taken (GRPH-2693) -------------------------------------------------------


def _adopt_flags() -> set[str]:
    """Every flag `gban adopt` accepts: the top-level ones and the adopt subcommand's."""
    import argparse
    parser = cli_mod._parser()
    flags = {s for a in parser._actions for s in a.option_strings}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            flags |= {s for a in action.choices["adopt"]._actions for s in a.option_strings}
    return flags


@pytest.fixture()
def held(guided, monkeypatch):
    """`guided`, where Docker's agentledger-web-1 holds 8080 (and 8090 is taken too), and the
    fake install runs the real port check on the ports it was handed."""
    monkeypatch.delenv(server_mod.ROOT_ENV, raising=False)
    state = guided["state"]
    busy = {8080, 8090}
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port not in busy)
    monkeypatch.setattr(server_mod, "_own_ports", lambda: set())
    monkeypatch.setattr(server_mod, "_holder", lambda port: (
        "Docker container agentledger-web-1 (compose project agentledger)"))
    state["opts"] = []

    def install(opts, say=lambda t: None, hand_off=True):
        state["installs"].append({"hand_off": hand_off})
        state["opts"].append((opts.web_port, opts.api_port, opts.https_port))
        server_mod.check_ports(opts.web_port, opts.api_port, opts.lan, opts.https_port)
        return server_mod.Result(code=0, web_url=URL,
                                 version="v1", root="/x", bind="127.0.0.1")

    monkeypatch.setattr(server_mod, "install", install)
    return guided


def test_a_taken_web_port_is_offered_the_next_free_one_and_the_install_uses_it(held, capsys):
    state = held["state"]
    state["answers"] = ["y", "", "n"]  # install, take the port offer ([Y/n]: empty is yes), apply

    _gban("adopt")

    assert state["asked"][:2] == [
        "gban: Install a Graphban server on this computer now? [y/N]",
        "gban: Port 8080 is held by Docker container agentledger-web-1 (compose project "
        "agentledger). Use 8100 instead for the web port? [Y/n]"]
    assert state["opts"] == [(8100, server_mod.DEFAULT_API_PORT, server_mod.DEFAULT_HTTPS_PORT)]


def test_yes_takes_the_offered_ports_without_a_prompt(held, capsys, monkeypatch):
    state = held["state"]
    monkeypatch.setattr(cli_mod, "_terminal", lambda: False)

    _gban("adopt", "--yes")

    err = capsys.readouterr().err
    assert "Use 8100 instead for the web port? [Y/n] yes (--yes)" in err
    assert state["asked"] == []
    assert state["opts"] == [(8100, server_mod.DEFAULT_API_PORT, server_mod.DEFAULT_HTTPS_PORT)]


def _flags_in(text: str) -> set[str]:
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", text))


def _adopt_part(err: str) -> str:
    """What the adopt printed, less the commands it names for another subcommand to run."""
    return re.sub(r"`gban server install[^`]*`", "", err)


def test_a_declined_offer_names_the_server_install_flags_and_adopt_again(held, capsys):
    repo, server, state = held["repo"], held["server"], held["state"]
    state["answers"] = ["y", "n"]

    assert _gban("adopt") != 0

    err = capsys.readouterr().err
    assert "`gban server install --web-port <port> --api-port <port> --https-port <port>`" in err
    assert "then `gban adopt` again" in err
    assert "pass --web-port" not in err
    assert _flags_in(_adopt_part(err)) <= _adopt_flags()
    assert state["installs"] == [] and server.writes == [] and adopt.manifests(repo) == []


def test_a_port_refused_inside_the_install_names_no_flag_adopt_lacks(held, capsys, monkeypatch):
    """A re-run whose env file already names a taken port: the install's own check refuses,
    and the adopt says it in adopt's words."""
    monkeypatch.setattr(server_mod, "will_read_ports_from_env", lambda: True)
    held["state"]["answers"] = ["y"]

    assert _gban("adopt") != 0

    err = capsys.readouterr().err
    assert "8080" in err and "agentledger-web-1" in err
    assert "`gban server install --web-port" in err and "`gban adopt` again" in err
    assert "pass --web-port" not in err
    assert _flags_in(_adopt_part(err)) <= _adopt_flags()


def test_no_free_port_near_a_taken_one_refuses_in_adopts_words(held, capsys, monkeypatch):
    monkeypatch.setattr(server_mod, "free_port", lambda port, lan, avoid=frozenset(): None)
    held["state"]["answers"] = ["y"]

    assert _gban("adopt") != 0

    err = capsys.readouterr().err
    assert "No free port was found" in err and "`gban server install --web-port" in err
    assert _flags_in(_adopt_part(err)) <= _adopt_flags()
