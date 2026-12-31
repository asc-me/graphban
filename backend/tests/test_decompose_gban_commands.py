"""GRPH-3061: decompose places the `gban <command>`s a PRD names on gban's own files.

From the GRPH-P151 dry run: "Output layout", "Terminal behaviour" and "When things go
wrong" got no touchpoints; `gban doctor`, `gban adopt`, `gban seats`, `gban agents` and
`gban keys` were reported unplaced; and the bare `keys` in "Commands" placed
`backend/app/services/keys.py`.
"""
from __future__ import annotations

import pytest

from app.services import blocks as blocks_svc
from app.services import prds as prd_svc
from tests.test_decompose_example_symbols import _describe, _quiet_search
from tests.decompose_call import decompose

# GRPH-P151 (body_hash b74b47788408a364), verbatim.
_P151 = """## Problem

The project owner, setting up a new repository on 2026-12-25, reported that gban's text output is really hard to read. It should be easy to understand what is going on and what they need to do.

Observed that day with gban 0.8.45rc8:

- `gban adopt` prints its plan as a file-by-file list. One line lists about 60 project ids, most of them bench projects. The decision being asked for is not set apart from the detail.
- `gban doctor` prints about 90 lines. It embeds the whole `gbfleet doctor` report, with passing checks at the same weight as failures. The failures are in the middle, several lines repeat their own fix, and unrelated repositories' fleet services are listed.
- `gban seats` printed 2,398 seats, most of them expired or belonging to finished waves.
- Most commands open with a poll line ("last poll ... at d612bed44; not checked against the server again within the hour") that asks nothing of the reader.
- Messages explain internal reasoning, and next steps are written inside sentences rather than on their own line.

The author accepted the proposed layout and these three answers ("yes thats a good first pass"). They are written in Output layout.

The author agreed to all four recommendations ("Agreed"). They are written in When things go wrong.

## Goals

- A person can tell from the first line whether the command worked.
- Anything the person must do is a command on its own line that can be copied and run as printed.
- Problems come before details, and passing checks are summarised.
- All gban commands share one layout.

## Non-goals

- Changing what any command does, its exit codes or its prompts' meaning.
- Changing the content of existing `--json` output.
- A full-screen terminal interface.
- Redesigning `gbfleet`'s own output when it is run directly.

## Output layout

Human output has up to four parts, in this order:

1. Result: one line saying what happened or what will happen, naming the project as id and tag.
2. Needs attention: one entry per problem, in plain words, each with its fix.
3. Details: short grouped facts, summarised by count where a list is long.
4. Next: the command or commands to run, one per line.

An empty part is left out entirely, including Needs attention. When nothing is wrong, the first line says everything is fine.

A long list of live entries shows the 20 most recently active, then a count of the rest and the flag that shows them.

Next prints one command per line, in the order to run them, each with a few words on what it does. It never joins several steps into one combined command. `adopt` normally shows just one. When there is more than one, the shared module prints a sequence of separate commands, never a composite one, and the few words beside each command say which step it is.

When a fix takes several steps, gban prints only the steps that can be run now, in order. If a later step needs something an earlier one produces, such as a new key or id, the earlier command's own Next gives the following one. A printed command never has a blank to fill in.

One shared module renders this layout. Commands hand it structured results rather than printing their own text. Every command passes its result in one small fixed structure with four fields: result, problems, details and next steps. Each problem carries its own fix. It uses the Python standard library only, since gban has no dependencies.

## Commands

- `adopt`: the plan says which project will be created or used, then summarises by group what changes in the repository, in home config and in services. `--verbose` lists each file.
- `doctor`: the summary counts passes, and only failures and unchecked items that matter to this repository are listed. The embedded fleet report is shown in full with `--verbose`.
- `seats`, `agents` and `keys`: live entries are listed by default, with a count of the rest and the flag that shows them.
- `login`, `whoami` and `setup`: the project, how it was chosen and the next step.
- Every other command moves to the shared layout.

## Terminal behaviour

Colour and symbols are used only when output goes to a terminal, and never carry meaning that the words do not. `NO_COLOR` is respected. Piped output is plain text. Text wraps to the terminal width, but a command to copy is never wrapped.

## When things go wrong

When a command fails partway, the first line says it stopped and at which step. Needs attention says why, Details lists what was already done, and Next gives the command to continue or undo. An unreachable server or an expired sign-in gets the same layout, never a raw error dump.

Each printed command line is one plain command, with no pipes or shell syntax. If the fix is not a command, such as asking a project owner for access, gban says so in a sentence.

Each command decides what counts as a problem, and the shared module only prints it. Something is a problem if it stopped the command, or will stop the person working in this repository. Checks that could not run are listed as "not checked" and are never counted as passes.

The 25-line limit on the `adopt` plan covers the whole output. Changes are grouped and counted, so a large repository does not make it longer. Problems are never cut to fit, so a plan with several can run over.

## Acceptance

- Every gban command's human output goes through the shared module, and a test fails when a command prints human output another way.
- The first line of every command's result states the outcome.
- Every fix and next step is on its own line, and a test parses each printed gban command through gban's own argument parser.
- No printed command contains a pipe or other shell syntax, and a fix that is not a command is printed as a sentence.
- A command that fails partway names the step it stopped at in its first line, lists what was already done, and gives the command to continue or undo. A test covers `gban adopt` failing after the project is created.
- An unreachable server and an expired sign-in are each printed in the shared layout, with no traceback.
- Checks that could not run are printed as "not checked" and are not included in the count of passes.
- `gban doctor` with no failures prints at most 15 lines, and with failures lists them before any passing detail.
- `gban doctor` lists only fleet services for this repository by default, and gives the count of failing services elsewhere.
- `gban adopt` prints a default plan of at most 25 lines in total for a repository with no Graphban files and no problems, and `--verbose` lists every file it will change.
- `gban seats`, `gban agents` and `gban keys` list the 20 most recently active live entries by default and state how many are hidden and how to show them.
- No default output lists more than 10 project ids; it gives the count and how to list the rest.
- The poll line is shown only when the poll failed or changed something.
- Existing `--json` fields, exit codes and values are unchanged, checked by tests.
- With `NO_COLOR` set, or with output piped, no escape codes are printed.
- Snapshot tests hold the printed output of `login`, `whoami`, `setup`, `adopt` and `doctor` for a success and a failure of each.
"""
_TITLE = ("Readable gban output: every command says what happened, what is wrong and what to "
          "do next")

_GBAN = "cli/src/gban"
_CLI = f"{_GBAN}/cli.py"
_KEYS = "backend/app/services/keys.py"


def _file(path, summary=""):
    return {"path": path, "kind": "file", "summary": summary}


_NODES = [
    _file(_CLI, "gban's argparse entry point; cmd_seats, cmd_agents and cmd_keys list them."),
    _file(f"{_GBAN}/doctor.py", "Checks a machine and repository."),
    _file(f"{_GBAN}/adopt.py", "Plans and applies Graphban files in a repository."),
    _file(f"{_GBAN}/config.py", "Stored login and default project."),
    _file("fleet/src/gbfleet/doctor.py", "The fleet's own health report."),
    _file("fleet/src/gbfleet/cli.py", "gbfleet's entry point."),
    _file(_KEYS, "API keys: mint, revoke and list keys for a project's services."),
    _file("backend/app/services/output.py", "Formats terminal output and summaries."),
]
_EDGES = [
    {"src": _CLI, "dst": f"{_CLI}::cmd_doctor", "type": "owns"},
    {"src": _CLI, "dst": f"{_CLI}::cmd_adopt", "type": "owns"},
    {"src": _CLI, "dst": f"{_GBAN}/doctor.py", "type": "imports"},
    {"src": _CLI, "dst": f"{_GBAN}/adopt.py", "type": "imports"},
]


@pytest.fixture
def dry(client, auth, monkeypatch):
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": _TITLE, "body": _P151}, headers=auth).json()
    _describe(prd["id"], _NODES, _EDGES)
    return decompose(client, auth, prd["id"])


def _by_section(dry):
    return {p["section"]: p for p in dry["proposals"]}


def _all_touchpoints(proposal):
    rows = [proposal, *(proposal.get("sub_items") or [])]
    return [t for row in rows for t in row["touchpoints"]]


#: Names no file, command or program: only the PRD's title says "gban" (GRPH-3479).
_TITLE_ONLY = "Terminal behaviour"


def test_no_p151_proposal_is_on_a_backend_file_and_only_the_title_match_is_unplaced(dry):
    """Sabotage: let `program_home` read the PRD's title again."""
    for section, proposal in _by_section(dry).items():
        tps = _all_touchpoints(proposal)
        if section == _TITLE_ONLY:
            assert tps == [] and section in dry["no_touchpoints"], tps
            continue
        assert tps, (section, proposal.get("blocker"))
        assert not [t for t in tps if t.startswith("backend/")], (section, tps)


@pytest.mark.parametrize("section", ["Output layout", "When things go wrong"])
def test_a_section_about_every_gban_command_gets_gban_files(dry, section):
    tps = _all_touchpoints(_by_section(dry)[section])
    assert tps and all(t.startswith(f"{_GBAN}/") for t in tps), tps


def test_bare_commands_listed_in_commands_place_gban_files_not_keys_py(dry):
    """Sabotage: stop passing `commands=` to `_resolve_named_things`."""
    tps = _all_touchpoints(_by_section(dry)["Commands"])
    assert _KEYS not in tps
    assert f"{_GBAN}/doctor.py" in tps and f"{_GBAN}/adopt.py" in tps, tps
    assert _CLI in tps, tps


def test_no_named_gban_command_is_reported_unplaced(dry):
    missed = {m["name"] for p in dry["proposals"] for m in p["unplaced_symbols"]}
    assert not {"gban doctor", "gban adopt", "gban seats", "gban agents",
                "gban keys"} & missed, missed


# --- `_place`, on the graph alone ------------------------------------------------------

def _graph(prd_text=_P151):
    from types import SimpleNamespace as NS

    nodes = [NS(path=n["path"], kind="file", name="", summary=n["summary"]) for n in _NODES]
    edges = [NS(src=e["src"], dst=e["dst"], type=e["type"]) for e in _EDGES]
    return blocks_svc._Graph(nodes, edges, set(), prd_text)


def test_a_clause_naming_gban_doctor_or_adopt_is_placed_on_its_cli_file():
    """Sabotage: drop the `graph.command_home` lookup in `_place`."""
    placed, missed = blocks_svc._place(
        "`gban doctor` with no failures prints at most 15 lines", "", _graph())
    assert placed == [f"{_GBAN}/doctor.py"] and missed == []
    placed, missed = blocks_svc._place(
        "A test covers `gban adopt` failing after the project is created.", "", _graph())
    assert placed == [f"{_GBAN}/adopt.py"] and missed == []


def test_a_clause_naming_several_commands_is_placed_on_each():
    placed, missed = blocks_svc._place(
        "`gban seats`, `gban agents` and `gban keys` list the 20 most recently active",
        "", _graph())
    assert placed == [f"{_CLI}::cmd_{c}" for c in ("seats", "agents", "keys")], placed
    assert missed == []
    placed, missed = blocks_svc._place(
        "`gban doctor` and `gban adopt` print the shared layout", "", _graph())
    assert placed == [f"{_GBAN}/doctor.py", f"{_GBAN}/adopt.py"] and missed == []


def test_a_bare_keys_listed_among_gban_commands_is_the_command():
    placed, missed = blocks_svc._place(
        "- `seats`, `agents` and `keys`: live entries are listed by default", "", _graph())
    assert _KEYS not in placed
    assert placed == [f"{_CLI}::cmd_{c}" for c in ("seats", "agents", "keys")], placed
    assert missed == []


def test_a_command_the_graph_does_not_know_is_still_unplaced():
    placed, missed = blocks_svc._place("`gban frobnicate` prints one line", "", _graph())
    assert placed == []
    assert [m["name"] for m in missed] == ["gban frobnicate"]


def test_a_bare_word_the_prd_does_not_name_as_a_command_is_not_one():
    assert prd_svc.listed_command_words("- `keys`: listed", {}) == {}
    commands = prd_svc.prd_commands("Run `gban keys` and `gban seats`.")
    assert prd_svc.listed_command_words("The `keys` table holds them.", commands) == {}
    assert prd_svc.listed_command_words("`seats` and `keys` list", commands) == {
        "seats": "gban seats", "keys": "gban keys"}


# --- the program directory is only for text that names nothing (the bounce) -------------

def _touchpoints_of(client, auth, monkeypatch, section, body):
    """`propose_touchpoints` paths for one section's text, in a PRD about gban."""
    from app.db import SessionLocal

    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": _TITLE, "body": _P151}, headers=auth).json()
    _describe(prd["id"], _NODES, _EDGES)
    db = SessionLocal()
    try:
        return [e["path"] for e in prd_svc.propose_touchpoints(
            db, db.get(prd_svc.Prd, prd["id"]), section, body)]
    finally:
        db.close()


def test_text_that_names_nothing_gets_the_program_directory(client, auth, monkeypatch):
    """The case the fallback is for, beside the two below that it is not for."""
    assert _touchpoints_of(client, auth, monkeypatch, "Wrapping",
                           "gban wraps text to the terminal width.") == [f"{_GBAN}/"]


def test_a_named_command_that_places_nothing_does_not_get_the_program_tree(
        client, auth, monkeypatch):
    """P138 "Test" part 5: the page prints the command, and the piece is not gban's tree.

    Sabotage: drop the `kind == "command"` condition before `program_home`.
    """
    tps = _touchpoints_of(
        client, auth, monkeypatch, "The button",
        "When gban is not there, the button is replaced by the `gban doctor` command to "
        "run on that machine.")
    assert f"{_GBAN}/" not in tps, tps


def test_a_named_file_that_is_left_out_does_not_get_the_program_tree(
        client, auth, monkeypatch):
    """A path the text names and only reads resolved; it is not "nothing named".

    Sabotage: drop `not offered` before `program_home`.
    """
    tps = _touchpoints_of(client, auth, monkeypatch, "The summary",
                          "gban's summary reads `backend/app/services/output.py`.")
    assert tps == [], tps


def test_corpus_pieces_that_name_a_command_keep_what_the_base_gave_them(
        client, auth, monkeypatch):
    """GRPH-P127 "Directory-resolved agent config" part 4 and GRPH-P138 "Test" part 5, on
    the repository's own graph, as the bounce reproduced them.

    Part 4 says "the `gbfleet mcp` entry … unchanged" and places nothing of its own: it
    inherits its section's three files, not `fleet/src/gbfleet/`. Part 5 is a web piece
    that names `gban harness test <name>`: no `cli/` path.
    """
    import time

    from tests.test_decompose_corpus import CORPUS, _dry_run, read_corpus, seed_repo_graph

    _quiet_search(monkeypatch)
    pieces = {}
    seeded = False
    for prd_id, section, opens in (
            ("GRPH-P127", "Directory-resolved agent config", "Owner accepted: Only the harness"),
            ("GRPH-P138", "Test", "The web Test button runs")):
        _id, _version, body = read_corpus(CORPUS / f"{prd_id}.md")
        prd = client.post("/api/prds", json={"title": prd_id, "body": body},
                          headers=auth).json()
        if not seeded:
            seed_repo_graph(prd["project_id"])
            seeded = True
        dry = _dry_run(client, auth, prd["id"], prd_id, time.perf_counter() + 120, ("", 0.0))
        proposal = _by_section(dry)[section]
        [piece] = [s for s in proposal["sub_items"] if opens in s["heading"]]
        pieces[prd_id] = (proposal, piece)
        for row in [p for p in dry["proposals"]] + [
                s for p in dry["proposals"] for s in p.get("sub_items") or []]:
            assert not {"cli/src/gban/", "fleet/src/gbfleet/"} & set(row["touchpoints"]), (
                prd_id, row.get("heading") or row["section"], row["touchpoints"])

    section, part4 = pieces["GRPH-P127"]
    assert part4["touchpoints"] == section["touchpoints"] == [
        "cli/src/gban/mcp.py", "cli/src/gban/setup.py", "fleet/src/gbfleet/mcp.py"]
    assert part4["touchpoints_inherited"] is True
    _section, part5 = pieces["GRPH-P138"]
    assert part5["touchpoints"] and part5["touchpoints"][0] == "web/", part5["touchpoints"]
    assert not [t for t in part5["touchpoints"] if t.startswith("cli/")], part5["touchpoints"]


# --- a list of commands in mid-sentence (the second bounce) ------------------------------

_MID_SENTENCE = [
    "Live entries are listed by default for `seats`, `agents` and `keys`, with a count.",
    "By default, `seats`, `agents` and `keys` list live entries.",
    "The gban commands `seats`, `agents` and `keys` list live entries.",
]
_HANDLERS = [f"{_CLI}::cmd_{c}" for c in ("seats", "agents", "keys")]


@pytest.mark.parametrize("clause", _MID_SENTENCE)
def test_a_list_of_commands_in_mid_sentence_is_placed_by_place(clause):
    """Sabotage: move the `^` of `_TICK_RUN` back outside its optional group."""
    placed, missed = blocks_svc._place(clause, "", _graph())
    assert placed == _HANDLERS and missed == [], (placed, missed)


def test_p151s_snapshot_clause_places_the_commands_the_prd_names():
    """`login`, `whoami` and `setup` are not commands the PRD names; `adopt` and `doctor` are."""
    placed, missed = blocks_svc._place(
        "Snapshot tests hold the printed output of `login`, `whoami`, `setup`, `adopt` and "
        "`doctor` for a success and a failure of each.", "", _graph())
    assert placed == [f"{_GBAN}/adopt.py", f"{_GBAN}/doctor.py"] and missed == []


@pytest.mark.parametrize("body", _MID_SENTENCE)
def test_a_list_of_commands_in_mid_sentence_is_placed_by_propose_touchpoints(
        client, auth, monkeypatch, body):
    """The handlers' file, not `services/keys.py` and not the whole `cli/src/gban/` tree."""
    tps = _touchpoints_of(client, auth, monkeypatch, "Lists", body)
    assert _CLI in [t.split("::", 1)[0] for t in tps], tps
    assert _KEYS not in tps and f"{_GBAN}/" not in tps, tps


def test_p151_commands_with_its_list_in_mid_sentence_places_no_backend_file(
        client, auth, monkeypatch):
    """The bullet "- `seats`, `agents` and `keys`: live entries …" reworded, as bounced."""
    was = ("- `seats`, `agents` and `keys`: live entries are listed by default, with a count "
           "of the rest and the flag that shows them.")
    now = ("- Live entries are listed by default for `seats`, `agents` and `keys`, with a "
           "count of the rest and the flag that shows them.")
    assert was in _P151
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": _TITLE, "body": _P151.replace(was, now)},
                      headers=auth).json()
    _describe(prd["id"], _NODES, _EDGES)
    dry = decompose(client, auth, prd["id"])
    tps = _all_touchpoints(_by_section(dry)["Commands"])
    assert _KEYS not in tps and not [t for t in tps if t.startswith("backend/")], tps
    assert _CLI in [t.split("::", 1)[0] for t in tps], tps


def test_one_bare_word_in_mid_sentence_is_not_a_command():
    """Sabotage: `if hits and (heads_item or len(hits) >= 2)` → `if hits`.

    One word is a command only at the head of a list item. "The `keys` table" and "`keys`
    and `rows`" name one of the PRD's commands, and say nothing of a list of them.
    """
    commands = prd_svc.prd_commands("Run `gban keys` and `gban seats`.")
    for text in ("The `keys` table holds them.", "Each of `keys` and `rows` is a table.",
                 "`keys`: the table", "They are stored in `keys`."):
        assert prd_svc.listed_command_words(text, commands) == {}, text
    assert prd_svc.listed_command_words("- `keys`: live entries", commands) == {
        "keys": "gban keys"}
    placed, _missed = blocks_svc._place("The `keys` table holds them.", "", _graph())
    assert placed == []


# --- a list of commands that wraps onto the next line (the third bounce) ------------------

_WRAPPED = [
    "- `seats`, `agents` and\n  `keys`: live entries are listed by default.",
    "- Live entries are listed by default for `seats`, `agents`\n  and `keys`, with a count "
    "of the rest.",
    "Live entries are listed by default for `seats`,\n`agents`, and\n`keys`.",
]


@pytest.mark.parametrize("clause", _WRAPPED)
def test_a_list_of_commands_that_wraps_is_placed_by_place(clause):
    """Sabotage: `_RUN_GAP` back to spaces and tabs only."""
    placed, missed = blocks_svc._place(clause, "", _graph())
    assert placed == _HANDLERS and missed == [], (placed, missed)


@pytest.mark.parametrize("body", _WRAPPED)
def test_a_list_of_commands_that_wraps_is_placed_by_propose_touchpoints(
        client, auth, monkeypatch, body):
    """On this one-section text only the third wording fails without the fix; the first two
    are pinned by the P151 dry run below, where the bounce reproduced them."""
    tps = _touchpoints_of(client, auth, monkeypatch, "Lists", body)
    assert _CLI in [t.split("::", 1)[0] for t in tps], tps
    assert _KEYS not in tps and f"{_GBAN}/" not in tps, tps


@pytest.mark.parametrize("now", _WRAPPED[:2])
def test_p151_commands_with_its_list_wrapped_places_no_backend_file(
        client, auth, monkeypatch, now):
    """P151's bullet hard-wrapped, both wordings as bounced: no `services/keys.py`."""
    was = ("- `seats`, `agents` and `keys`: live entries are listed by default, with a count "
           "of the rest and the flag that shows them.")
    assert was in _P151
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": _TITLE, "body": _P151.replace(was, now)},
                      headers=auth).json()
    _describe(prd["id"], _NODES, _EDGES)
    dry = decompose(client, auth, prd["id"])
    tps = _all_touchpoints(_by_section(dry)["Commands"])
    assert _KEYS not in tps and not [t for t in tps if t.startswith("backend/")], tps
    assert _CLI in [t.split("::", 1)[0] for t in tps], tps
    missed = {m["name"] for p in dry["proposals"] for m in p["unplaced_symbols"]}
    assert not {"gban seats", "gban agents", "gban keys"} & missed, missed


def test_a_blank_line_or_a_new_list_item_does_not_join_two_lists():
    """One line break is a wrapped paragraph. A blank line ends it, and so does a list
    marker: each of these holds one of the PRD's commands on either side, never two in a run.

    Sabotage: let `_RUN_GAP` cross any whitespace (`\\s*`).
    """
    commands = prd_svc.prd_commands("Run `gban keys` and `gban seats`.")
    for text in ("The table is `seats` and\n\n`keys` is another.",
                 "Stored in `seats`,\n \t\n`keys` holds the rest.",
                 "- one table is `seats`\n- `keys` and `rows` are the others",
                 "- the first is `seats` and\n- `keys` the second",
                 "1. the first is `seats`,\n2. `keys` the second",
                 "The first is `seats`\n`keys` the second."):
        assert prd_svc.listed_command_words(text, commands) == {}, text
    # Wrapped, they are one list.
    for text in ("`seats` and\n`keys` list", "`seats`,\n  `keys` list", "`seats`\nor `keys`",
                 "`seats`, and\n`keys`", "`seats` /\n\t`keys`"):
        assert prd_svc.listed_command_words(text, commands) == {
            "seats": "gban seats", "keys": "gban keys"}, text
    # A wrapped head of a list item is still a head.
    assert prd_svc.listed_command_words("- `rows` and\n  `keys`: listed", commands) == {
        "keys": "gban keys"}
    placed, _missed = blocks_svc._place(
        "The table is `seats` and\n\n`keys` is another.", "", _graph())
    assert placed == []


def test_a_command_given_in_full_counts_towards_the_run_a_bare_word_needs():
    """"`gban seats` and `keys` list …": the run names two of the PRD's commands, one in
    full. Before, only `cmd_seats` was placed and `keys` was dropped without a word.

    Sabotage: `len(hits) + len(full) >= 2` → `len(hits) >= 2`.
    """
    commands = prd_svc.prd_commands("Run `gban keys` and `gban seats`.")
    assert prd_svc.listed_command_words("`gban seats` and `keys` list", commands) == {
        "keys": "gban keys"}
    # Another program's command, or one the PRD does not name, is not one of the two.
    for text in ("`gbfleet seats` and `keys` list", "`gban frobnicate` and `keys` list",
                 "`git status` and `keys` list"):
        assert prd_svc.listed_command_words(text, commands) == {}, text
    placed, missed = blocks_svc._place(
        "`gban seats`, `gban agents` and\n`keys` list live entries.", "", _graph())
    assert placed == _HANDLERS and missed == [], (placed, missed)


# --- CRLF, search hits and blocks (GRPH-3084) ---------------------------------------------

@pytest.mark.parametrize("now", _WRAPPED[:2])
def test_p151_with_its_list_wrapped_and_crlf_line_endings_places_no_backend_file(
        client, auth, monkeypatch, now):
    """Sabotage: drop the `\\r\\n` replacement in `listed_command_words`."""
    was = ("- `seats`, `agents` and `keys`: live entries are listed by default, with a count "
           "of the rest and the flag that shows them.")
    assert was in _P151
    body = _P151.replace(was, now).replace("\n", "\r\n")
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": _TITLE, "body": body}, headers=auth).json()
    assert "\r\n" in prd["body"], "the save normalised the body, so this tests nothing"
    _describe(prd["id"], _NODES, _EDGES)
    dry = decompose(client, auth, prd["id"])
    tps = _all_touchpoints(_by_section(dry)["Commands"])
    assert not [t for t in tps if t.startswith("backend/")], tps
    assert _CLI in [t.split("::", 1)[0] for t in tps], tps


def test_crlf_does_not_join_lists_a_blank_line_or_a_new_item_separates():
    commands = prd_svc.prd_commands("Run `gban keys` and `gban seats`.")
    for text in ("The table is `seats` and\r\n\r\n`keys` is another.",
                 "Stored in `seats`,\r\n \t\r\n`keys` holds the rest.",
                 "- the first is `seats` and\r\n- `keys` the second"):
        assert prd_svc.listed_command_words(text, commands) == {}, text
    assert prd_svc.listed_command_words("`seats`, and\r\n  `keys` list", commands) == {
        "seats": "gban seats", "keys": "gban keys"}


def test_a_search_hit_outside_the_program_is_dropped_for_a_section_that_names_no_file(
        client, auth, monkeypatch):
    """Every other test here stubs search to find nothing, so none reached this filter.

    Sabotage: drop the `program_dir and not path.startswith(...)` check on search hits.
    """
    from types import SimpleNamespace as NS

    _quiet_search(monkeypatch)
    body = _P151.replace("Colour and symbols are used", "gban uses colour and symbols")
    assert body != _P151
    prd = client.post("/api/prds", json={"title": _TITLE, "body": body}, headers=auth).json()
    _describe(prd["id"], _NODES, _EDGES)
    hits = [(NS(path=_KEYS, kind="file"), 0.95), (NS(path=f"{_GBAN}/config.py", kind="file"), 0.9)]
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: hits)
    dry = decompose(client, auth, prd["id"])
    tps = _all_touchpoints(_by_section(dry)["Terminal behaviour"])
    # The hit inside the program is kept: search ran, and its score is over the floor.
    assert f"{_GBAN}/config.py" in tps, tps
    assert all(t.startswith(f"{_GBAN}/") for t in tps), tps


def _blocks(*sections):
    from types import SimpleNamespace as NS

    nodes = [NS(path=n["path"], kind="file", name="", summary=n["summary"]) for n in _NODES]
    edges = [NS(src=e["src"], dst=e["dst"], type=e["type"]) for e in _EDGES]
    blocks, _unplaced = blocks_svc.propose(
        [(name, "\n".join(clauses), clauses) for name, clauses in sections],
        nodes, edges, set(), _P151)
    return blocks


_DOCTOR = "`gban doctor` prints at most 15 lines."
_SEATS = "`gban seats` lists the 20 most recently active."


def test_clauses_that_only_name_commands_do_not_start_a_block():
    """Sabotage: `u["anchored"] = list(u["placed"])` in `blocks.propose`."""
    assert _blocks(("Commands", [_DOCTOR, _SEATS])) == []
    # The same two files named as files do make one.
    assert len(_blocks(("Commands", [
        f"`{_GBAN}/doctor.py` prints at most 15 lines.",
        f"`{_CLI}` lists the 20 most recently active."]))) == 1


def test_a_command_two_sections_name_does_not_join_their_blocks():
    """Sabotage: `u["anchored"] = list(u["placed"])` in `blocks.propose`."""
    keys = f"`{_KEYS}` returns the live keys `{_GBAN}/config.py` stores"
    output = ("`backend/app/services/output.py` counts what `fleet/src/gbfleet/doctor.py` "
              "reports")
    apart = [b["sections"] for b in _blocks(("Keys", [keys]), ("Output", [output]))]
    assert apart == [["Keys"], ["Output"]]
    named = _blocks(("Keys", [f"{keys}, as `gban doctor` prints."]),
                    ("Output", [f"{output}, as `gban doctor` prints."]))
    assert [b["sections"] for b in named] == apart, named
