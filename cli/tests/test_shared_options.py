"""GRPH-3046 — `--project`, `--server` and `--json` work after the verb as well as before it,
and every `gban` command the product prints parses."""
from __future__ import annotations

import argparse
import ast
import json
import re
import shlex
from pathlib import Path

import pytest

from gban.cli import PASS_THROUGH, _parser

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "cli" / "src" / "gban"

#: What a required positional or option needs before a verb parses at all.
NEEDS = {
    ("seats", "issue"): ["worker"],
    ("agents", "role"): ["A1", "worker"],
    ("keys", "mint"): ["--role", "worker"],
    ("harness", "test"): ["claude"],
    ("prd", "export"): ["GRPH-P1", "--corpus"],
}


def _verbs(parser, path=()):
    """Every verb path that can be typed on its own, from the parser itself."""
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if path and not any(a.required for a in subs):
        yield path
    for action in subs:
        for name, child in action.choices.items():
            yield from _verbs(child, (*path, name))


VERBS = [v for v in _verbs(_parser()) if v[0] not in PASS_THROUGH]


def _parse(*words):
    return vars(_parser().parse_args(list(words)))


def _refused(capsys, *words) -> str:
    with pytest.raises(SystemExit) as stop:
        _parser().parse_args(list(words))
    assert stop.value.code == 2
    return capsys.readouterr().err


@pytest.mark.parametrize("verb", VERBS, ids=" ".join)
@pytest.mark.parametrize("option", [["--project", "X"], ["--server", "http://s"], ["--json"]],
                         ids=lambda o: o[0])
def test_after_every_verb_means_what_it_means_before(verb, option):
    words = [*verb, *NEEDS.get(verb, [])]
    before = _parse(*option, *words)
    assert _parse(*words, *option) == before
    assert before != _parse(*words)


def test_a_value_before_the_verb_survives_the_verbs_own_parser():
    got = _parse("--project", "X", "--json", "code", "map", "--server", "http://s",
                 "service", "status")
    assert (got["project"], got["as_json"], got["server"]) == ("X", True, "http://s")


@pytest.mark.parametrize("words", [
    ("--project", "one", "adopt", "--project", "two"),
    ("--server", "one", "setup", "--server", "two"),
    ("stack", "--project", "one", "map", "--project", "two"),
    ("--project", "one", "code", "map", "service", "status", "--project", "two"),
])
def test_two_different_values_are_refused_and_both_named(capsys, words):
    err = _refused(capsys, *words)
    assert "'one'" in err and "'two'" in err


def test_the_same_value_twice_is_accepted():
    assert _parse("--project", "X", "adopt", "--project", "X")["project"] == "X"


def test_fleet_and_mcp_are_left_alone():
    got = _parse("--project", "X", "fleet", "until", "--project", "Y", "--json")
    assert got["project"] == "X" and got["as_json"] is False
    assert got["rest"] == ["until", "--project", "Y", "--json"]
    got = _parse("--server", "http://a", "mcp", "--fleet", "--server", "http://b")
    assert (got["server"], got["mcp_server"], got["fleet"]) == ("http://a", "http://b", True)


def test_the_parsed_result_carries_no_per_level_leftovers():
    assert not [k for k in _parse("code", "map", "--project", "X", "--json") if k[0] == "_"]


# --- every printed command parses -------------------------------------------------------------

def _strings(tree):
    """Each string the module can print, an f-string whole with `{expr}` for its values.
    Docstrings are not printed."""
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                skip.add(id(node.body[0].value))
        if isinstance(node, ast.JoinedStr):
            skip.update(id(v) for v in node.values if isinstance(v, ast.Constant))
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            yield node.lineno, "".join(
                v.value if isinstance(v, ast.Constant)
                else "gban" if ast.unparse(v.value) == "PROG" else "{value}"
                for v in node.values)


def _commands(text):
    """The commands in one string: in backticks, after `usage:`, or a line that is a command
    and nothing else."""
    yield from re.findall(r"`(gban [^`]+)`", text)
    yield from re.findall(r"usage: (gban [^\n]+)", text)
    for line in text.splitlines():
        # A colon or a full stop makes it a message that starts with the program's name.
        if re.fullmatch(r"\s*(?:run: )?gban (?!reads |session)[^`:.;]+(?:://\S+)?[^`:.;]*", line):
            yield line.strip().removeprefix("run: ")


def _printed():
    found = {}
    for path in sorted(SRC.glob("*.py")):
        for line, text in _strings(ast.parse(path.read_text(encoding="utf-8"))):
            for command in _commands(text):
                found.setdefault(command, f"{path.name}:{line}")
    tree = ast.parse((ROOT / "backend/app/services/machines.py").read_text(encoding="utf-8"))
    adopt = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
             and getattr(n.targets[0], "id", "") == "ADOPT_COMMAND"]
    assert len(adopt) == 1
    found.setdefault(adopt[0], "machines.py ADOPT_COMMAND")
    listed = json.loads((ROOT / "web/src/lib/gban-agents.json").read_text(encoding="utf-8"))
    for command in listed["commands"]:
        if command.startswith("gban "):
            found.setdefault(command, "gban-agents.json")
    return found


def _argv(command):
    """A placeholder becomes a value a number option takes too; `[--flag]` is an optional flag."""
    command = re.sub(r"<[^>]*>|\{[^}]*\}|…", "1", command)
    return shlex.split(command.replace("[", "").replace("]", ""))[1:]


def _problem(command, capsys):
    """Why the command does not parse, or "" when it does."""
    argv = _argv(command)
    while True:
        try:
            _parser().parse_args(argv)
            return ""
        except SystemExit as stop:
            err = capsys.readouterr().err
            if not stop.code:
                return ""  # --help
        # Text that names a flag ("`gban adopt --project`") leaves its value out. The flag is
        # known, or argparse would not ask for its value; the words before it are still checked.
        if not re.search(rf"argument {re.escape(argv[-1])}: expected one argument", err):
            return err.strip().splitlines()[-1]
        argv = argv[:-1]


PRINTED = _printed()
#: The verb itself is filled in at run time (`gban {act}`), so there is nothing to parse here.
FILLED_IN = {c for c in PRINTED if c.startswith("gban {")}


def test_the_sweep_finds_the_commands_that_failed():
    assert {"gban setup --project <id>", "gban setup --project {value}",
            "gban adopt --project <id>", "gban adopt --project {project}",
            "gban --project {project} setup", "gban swamp setup",
            "gban adopt --undo", "gban fleet -- --help"} <= set(PRINTED)
    assert len(FILLED_IN) <= 2, FILLED_IN


@pytest.mark.parametrize("command", sorted(set(PRINTED) - FILLED_IN))
def test_every_printed_command_parses(command, capsys):
    assert not (why := _problem(command, capsys)), f"{PRINTED[command]}: `{command}`: {why}"


def test_a_command_that_does_not_parse_is_reported(capsys):
    assert "unrecognized arguments" in _problem("gban adopt --porject X", capsys)
    assert _problem("gban adoptt", capsys)
