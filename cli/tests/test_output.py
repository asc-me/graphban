"""PRD-151 Output layout — the shared module every gban command renders through."""
from __future__ import annotations

import ast
import json
import os
import subprocess
from pathlib import Path

import pytest

from gban import output
from gban.output import Detail, LayoutError, NotChecked, Output, passes, Problem, Step, project_label, render


def test_parts_come_in_order_result_attention_details_next():
    text = render(Output(
        result="Adopting agentledger (gb) will write 3 files.",
        problems=[Problem("The API key is expired.", Step("gban login", "sign in again"))],
        details=[Detail("Files", items=("a", "b", "c"))],
        next=[Step("gban adopt --apply", "write the files")],
    ))
    lines = text.splitlines()
    assert lines[0] == "Adopting agentledger (gb) will write 3 files."
    heads = [l for l in lines if l.endswith(":") and not l.startswith(" ")]
    assert heads == ["Needs attention:", "Details:", "Next:"]
    assert lines.index("Needs attention:") < lines.index("Details:") < lines.index("Next:")


def test_an_empty_part_is_left_out_and_nothing_wrong_says_fine():
    assert render(Output()) == output.ALL_FINE
    text = render(Output(details=[Detail("Checks passed", "12")]))
    assert text.splitlines()[0] == output.ALL_FINE
    assert "Needs attention" not in text and "Next" not in text


def test_a_result_line_is_kept_when_nothing_is_wrong():
    text = render(Output(result="Everything is fine for agentledger (gb)."))
    assert text == "Everything is fine for agentledger (gb)."


def test_each_problem_carries_its_own_fix():
    with pytest.raises(LayoutError):
        Problem("Something broke.")
    text = render(Output(result="Doctor found 1 problem.", problems=[
        Problem("gbfleet is not installed.", "install it from the release page")]))
    assert "  - gbfleet is not installed." in text
    assert "    fix: install it from the release page" in text


def test_next_prints_one_command_per_line_with_its_words():
    text = render(Output(result="ok", next=[Step("gban adopt --apply", "write the files")]))
    assert text.splitlines()[-1] == "  gban adopt --apply  # write the files"


def test_several_steps_are_separate_commands_naming_their_step():
    text = render(Output(result="ok", next=[
        Step("gban login", "sign in"), Step("gban adopt", "plan the repo")]))
    tail = text.splitlines()[-2:]
    assert tail == ["  gban login  # step 1 of 2; sign in",
                    "  gban adopt  # step 2 of 2; plan the repo"]


@pytest.mark.parametrize("cmd", [
    "gban login && gban adopt", "gban login; gban adopt", "a || b",
    "gban seats --project <id>", "gban key renew {key}", "gban prd show ...",
    "gban login --key ____",
])
def test_a_printed_command_never_has_a_blank_or_joins_steps(cmd):
    with pytest.raises(LayoutError):
        Step(cmd, "does something")


def test_project_label_is_id_and_tag():
    assert project_label("agentledger", "gb") == "agentledger (gb)"
    assert project_label("agentledger") == "agentledger"
    assert project_label("agentledger", "agentledger") == "agentledger"


def test_no_default_output_lists_more_than_ten_ids_and_says_how_to_list_the_rest():
    ids = [f"bench-{i}" for i in range(60)]
    text = render(Output(result="ok", details=[
        Detail("Projects", items=ids, more=Step("gban projects", "list them"))]))
    printed = [i for i in ids if i in text.replace(",", " ").split()]
    assert len(printed) == output.LIST_LIMIT
    assert "Projects (60):" in text and "and 50 more" in text
    assert "    gban projects  # list them" in text


def test_a_long_list_with_no_command_to_list_the_rest_is_refused():
    ids = [f"bench-{i}" for i in range(30)]
    with pytest.raises(LayoutError, match="no `more` command"):
        render(Output(result="ok", details=[Detail("Projects", items=ids)]))
    # At the limit nothing is left out, so nothing needs listing.
    assert "and" not in render(Output(result="ok", details=[
        Detail("Projects", items=ids[:output.LIST_LIMIT])]))


def test_problems_with_no_result_still_open_with_a_result_line():
    one = render(Output(problems=[Problem("x", "y")]))
    assert one.splitlines()[:3] == ["1 problem needs attention.", "", "Needs attention:"]
    two = render(Output(problems=[Problem("x", "y"), Problem("z", "w")]))
    assert two.splitlines()[0] == "2 problems need attention."


@pytest.mark.parametrize("out", [
    Output(), Output(problems=[Problem("x", "y")]),
    Output(details=[Detail("a", "b")]), Output(next=[Step("gban adopt", "plan the repo")]),
    Output(result="  \n "),
])
def test_output_never_opens_with_a_blank_line(out):
    first = render(out).splitlines()[0]
    assert first.strip() and not first.startswith(" ")


def test_a_command_comes_with_a_few_words_on_what_it_does():
    with pytest.raises(LayoutError, match="few words"):
        Step("gban adopt", "  ")
    with pytest.raises(TypeError):
        Step("gban adopt")


def test_a_short_list_is_printed_whole():
    text = render(Output(result="ok", details=[Detail("Projects", items=["a", "b"])]))
    assert "  Projects (2): a, b" in text


def test_a_doctor_shaped_result_lists_failures_first_and_stays_short():
    checks = [f"check {i}" for i in range(40)]
    clean = render(Output(result="Doctor: everything is fine for agentledger (gb).",
                          details=[Detail("Passed", items=checks, more=Step("gban doctor --all", "show every check"))]))
    assert len(clean.splitlines()) <= 15
    failing = render(Output(
        result="Doctor: 1 check failed for agentledger (gb).",
        problems=[Problem("The key cannot supervise.", Step("gban key renew", "mint a new key"))],
        details=[Detail("Passed", items=checks, more=Step("gban doctor --all", "show every check"))]))
    lines = failing.splitlines()
    assert lines.index("  - The key cannot supervise.") < lines.index("Details:")


def test_checks_that_could_not_run_are_not_checked_and_not_passes():
    out = render(Output(not_checked=[NotChecked("Server reachable", "no network")]))
    lines = out.splitlines()
    assert lines[0] == "No problems found; 1 not checked."
    assert "Not checked:" in lines and "  - Server reachable (no network)" in lines
    assert "Everything is fine" not in out
    assert passes(3, 0, 2) == "3 passed, 2 not checked"
    assert passes(3, 1, 0) == "3 passed, 1 failed"


def test_not_checked_sits_between_problems_and_details():
    out = render(Output(problems=[Problem("Bad.", "fix it")], not_checked=[NotChecked("X")],
                        details=[Detail("D", "v")]))
    assert out.index("Needs attention:") < out.index("Not checked:") < out.index("Details:")
    assert out.splitlines()[0] == "1 problem needs attention; 1 not checked."


def test_standard_library_only():
    src = Path(output.__file__).read_text()
    roots = {(n.module or "").split(".")[0] for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.ImportFrom)}
    roots |= {a.name.split(".")[0] for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.Import) for a in n.names}
    assert roots <= {"__future__", "os", "re", "shutil", "sys", "textwrap", "dataclasses"}


class _Tty:
    def __init__(self, tty): self._tty = tty
    def isatty(self): return self._tty


def _sample():
    long_cmd = "gban adopt --project " + "x" * 120
    return Output(
        result="Adopt will change " + "many files " * 20,
        problems=[Problem("The key is missing " + "badly " * 20, Step(long_cmd, "set it"))],
        details=[Detail("Projects", items=["a", "b"])], next=[Step("gban doctor", "check")]), long_cmd


def test_piped_output_has_no_escape_codes_and_is_not_wrapped():
    out, _ = _sample()
    text = render(out)
    assert "\x1b" not in text
    assert not output.use_color(_Tty(False), env={})


def test_no_color_is_respected_even_on_a_terminal():
    assert output.use_color(_Tty(True), env={})
    assert not output.use_color(_Tty(True), env={"NO_COLOR": "1"})
    assert not output.use_color(_Tty(True), env={"TERM": "dumb"})


def test_color_styles_headings_only_and_words_stay_the_same():
    out, _ = _sample()
    colored = render(out, color=True)
    assert "\x1b[" in colored
    import re as _re
    assert _re.sub(r"\x1b\[[0-9;]*m", "", colored) == render(out)


def test_wrap_to_width_never_wraps_a_command():
    out, long_cmd = _sample()
    text = render(out, width=60)
    assert f"  {long_cmd}" in text.splitlines()[-4:] or any(l.strip().startswith(long_cmd) for l in text.splitlines())
    for line in text.splitlines():
        if not line.strip().startswith("gban "):
            assert len(line) <= 60


def test_step_refuses_pipes_and_shell_syntax():
    import pytest
    from gban.output import LayoutError, Step
    for bad in ("gban seats | head", "gban doctor > out.txt", "echo `id`", "echo $(id)",
                "gban doctor &"):
        with pytest.raises(LayoutError):
            Step(bad, "does a thing")
    assert Step("gban doctor", "checks").command == "gban doctor"


def test_step_reads_shell_syntax_as_a_shell_does_quoted_text_is_one_word():
    """A shell-quoted word is not syntax: `shlex.quote` output for a URL with `&` or `;` in it
    is one plain command. What a shell still runs inside double quotes is still refused."""
    import shlex
    for word in ("http://h/?a=1&b=2", "http://h/?a=1;b=2", "a|b", "a>b", "it's & more",
                 "a && b", "say `hi`", "cost $(1)"):
        cmd = f"gban adopt --server {shlex.quote(word)} --apply"
        assert Step(cmd, "make these changes").command == cmd
    assert Step('gban adopt --server "http://h/?a=1&b=2"', "plans").command
    assert Step("gban adopt --server http://h/?a=1\\&b=2", "plans").command
    for bad in ('echo "$(id)"', 'echo "`id`"', "gban doctor 'a' | head", "echo 'a' && echo b",
                "gban doctor '&' &", "echo 'a' ; echo b", "echo 'a\nb'",
                # A quote never closed quotes nothing: the rest is still read.
                "echo 'a | sh", 'echo "a | sh', "echo it's | sh"):
        with pytest.raises(LayoutError):
            Step(bad, "does a thing")


def test_not_checked_is_wrapped_and_its_heading_styled_like_the_other_parts():
    out = output.Output(not_checked=[output.NotChecked("the server " * 8, "no network")])
    plain = output.render(out, width=30)
    assert all(len(line) <= 30 for line in plain.splitlines())
    assert "\x1b[" not in plain
    assert f"\x1b[1;36m{output.NOT_CHECKED}:\x1b[0m" in output.render(out, color=True)


def test_unreachable_and_expired_signin_use_shared_layout(monkeypatch, capsys):
    """A failure partway prints Result / Needs attention / Details / Next, no traceback."""
    from gban import cli as cli_mod
    from gban.client import NoSession, Unreachable

    for exc, code, fix in ((Unreachable("connection refused"), cli_mod.EXIT_UNREACHABLE, "gban doctor"),
                           (NoSession("session expired"), cli_mod.EXIT_NO_SESSION, "gban login")):
        def boom(args, _e=exc):
            raise _e
        monkeypatch.setitem(cli_mod.COMMANDS, "agents", boom)
        monkeypatch.setattr(cli_mod, "_poll", lambda a: None)
        monkeypatch.setattr(cli_mod, "_adopt_keys", lambda a: None)
        assert cli_mod.main(["agents"]) == code
        err = capsys.readouterr().err
        assert err.splitlines()[0].startswith("gban agents stopped:")
        for part in ("Needs attention:", "Details:", "Next:", f"  {fix}"):
            assert part in err
        assert "Traceback" not in err


@pytest.mark.parametrize("why", ["", "  "])
def test_a_failure_with_no_reason_still_prints(capsys, why):
    """A server can refuse with an empty list of reasons; that was a LayoutError traceback."""
    output.fail("gban: the server refused the app map (HTTP 422).", why, "try again")
    assert "no reason was given" in capsys.readouterr().err


SOURCES = ["--project", "$GRAPHBAN_PROJECT"]


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("verb", [
    ["seats"], ["seats", "--json"], ["agents"], ["keys"], ["flow"],
    ["setup"], ["setup", "--json"], ["adopt"], ["adopt", "--json"], ["swamp", "setup"],
    ["code", "map"], ["scan"], ["stack", "map"]], ids=" ".join)
def test_an_unmatched_project_names_the_value_its_source_and_what_could_be_meant(
        unmatched, capsys, verb, source):
    """GRPH-3103: "project not found" alone did not say which value, or what to type instead."""
    run = unmatched(source)
    assert run(verb) == 1
    got = capsys.readouterr()
    assert got.out == ""
    _names_the_value(got.err, source)


@pytest.mark.parametrize("source", SOURCES)
def test_doctor_names_an_unmatched_project_its_source_and_keeps_checking(
        unmatched, monkeypatch, capsys, source):
    """GRPH-3105: doctor's project check said only `nosuch: project not found`."""
    from gban import cli as cli_mod

    run = unmatched(source)

    class Server:
        def call(self, method, path, body=None, **kw):
            if path.startswith("/api/fleet?"):
                raise cli_mod.doctor_mod.Refused(404, "project not found")
            return {"email": "t@example.com"}

    monkeypatch.setattr(cli_mod.doctor_mod, "authenticated", lambda url, **kw: Server())
    monkeypatch.setattr(cli_mod.doctor_mod, "local", lambda *a: [
        cli_mod.doctor_mod._line("local", cli_mod.doctor_mod.PASS, "ran anyway", "yes")])
    code = run(["doctor", "--no-report", "--json"])
    lines = json.loads(capsys.readouterr().out)["lines"]
    checks = [l for l in lines if l["name"] == "project"]
    assert [l["status"] for l in checks] == [cli_mod.doctor_mod.FAIL]
    detail = checks[0]["detail"]
    assert f"'nosuch', from {source}," in detail
    assert "p00 (T00)" in detail and "p09 (T09)" in detail
    assert "p10" not in detail and "and 2 more" in detail
    assert any(l["name"] == "ran anyway" for l in lines)
    assert code == 1

    assert run(["doctor", "--no-report"]) == 1
    text = " ".join("".join(capsys.readouterr()).split())
    assert f"named by {source})" in text
    assert "and 2 more" in text


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("verb", [["code", "map"], ["scan"]], ids=" ".join)
def test_a_map_or_scan_on_an_api_key_names_the_unmatched_project(
        unmatched, monkeypatch, capsys, verb, source):
    """With a key the server is asked, and refuses the value in its own words. A failure about
    something else keeps those words."""
    from gban import cli as cli_mod

    run = unmatched(source)
    monkeypatch.setenv("GRAPHBAN_API_KEY", "k")
    said = ["get_code_map: project 'nosuch' is outside this key's read scope (in scope: p00)"]

    def fail(*a, **kw):
        raise cli_mod.codemap.MapError(said[0])

    monkeypatch.setattr(cli_mod.codemap, "build", fail)
    monkeypatch.setattr(cli_mod.scan_mod, "run_scan", fail)
    assert run(verb) == 1
    _names_the_value(capsys.readouterr().err, source)

    said[0] = "git ls-files failed"
    assert run(verb) == 1
    assert "git ls-files failed" in capsys.readouterr().err.split("Needs attention:")[1]


@pytest.mark.parametrize("source", SOURCES)
def test_a_stack_map_post_on_an_api_key_names_the_unmatched_project(
        unmatched, monkeypatch, capsys, source):
    from gban import cli as cli_mod
    from gban.client import Refused

    run = unmatched(source)
    monkeypatch.setenv("GRAPHBAN_API_KEY", "k")

    def refuse(*a, **kw):
        raise Refused(403, "write access on the project is required to post an app topology")

    monkeypatch.setattr(cli_mod.stackmap, "post_record", refuse)
    assert run(["stack", "map"]) == 1
    _names_the_value(capsys.readouterr().err, source)


@pytest.fixture
def unmatched(monkeypatch, tmp_path):
    """`nosuch` named by one source, in a git checkout, with 12 readable projects and no key."""
    from gban import cli as cli_mod
    from gban.client import Refused

    rows = [{"id": f"p{i:02d}", "tag": f"T{i:02d}"} for i in range(12)]

    class Client:
        def call(self, method, path, body=None, **kw):
            if path == "/api/projects":
                return rows
            raise Refused(404, "project not found")

    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")  # something for `stack map` to map
    subprocess.run([*git, "add", "Dockerfile"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    for name in ("GRAPHBAN_PROJECT", "GRAPHBAN_API_KEY", "GBFLEET_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli_mod.doctor_mod, "supervisor_key_candidates", lambda *a, **kw: [
        ("env", k) for k in [os.environ.get("GRAPHBAN_API_KEY")] if k])
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, **kw: Client())
    monkeypatch.setattr(cli_mod, "_poll", lambda a: None)
    monkeypatch.setattr(cli_mod, "_adopt_keys", lambda a: None)

    def named_by(source):
        if source == "--project":
            named = ["--project", "nosuch"]
        else:
            monkeypatch.setenv("GRAPHBAN_PROJECT", "nosuch")
            named = []
        return lambda verb: cli_mod.main(["--server", "http://x", *named, *verb])

    return named_by


def _names_the_value(err, source):
    attention = err.split("Needs attention:")[1]
    assert f"'nosuch', from {source}," in attention
    assert f"set {source} to a project's id or tag" in attention
    assert "p00 (T00)" in attention and "p09 (T09), and 2 more" in attention
    assert "p10" not in attention
