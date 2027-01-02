"""decompose_prd never proposes a touchpoint the repository no longer has (GRPH-2012).

Seen on GRPH-P105 S1: the section named `web/src/features/settings/CredentialsPanel.tsx`
and the proposal came back with `web/src/features/provider/ProviderView.tsx`, a path
origin/main does not have. The server holds no checkout; a node `describe_code` marked
stale (`fresh=False`) is the graph saying the file is gone, and decompose must read it.
"""
import pytest
from types import SimpleNamespace

from app.services import prds as prd_svc
from tests.decompose_call import decompose

_GONE = "web/src/features/provider/ProviderView.tsx"
_NAMED = "web/src/features/settings/CredentialsPanel.tsx"


def test_a_stale_node_is_never_proposed_and_a_named_live_path_is(client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph

    # Search still ranks the gone file's old summary highest, over the floor.
    def fake_search(_db, _query, _project_id, top_k=5):
        return [(SimpleNamespace(path=_GONE, fresh=False), 0.95)][:top_k]

    monkeypatch.setattr("app.services.code_graph.search_code", fake_search)

    body = (
        "# Providers\n\n## 7. S1 — Per-job decider resolution\n"
        # Names both: the gone file verbatim, as a stale PRD would, and the live one.
        f"The decider is chosen per job. Update `{_NAMED}` to show it; "
        f"it used to live in `{_GONE}`.\n\n"
        "## Acceptance\n- each job resolves its own decider\n"
    )
    prd = client.post("/api/prds", json={"title": "Deciders", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": _GONE, "kind": "file", "summary": "the provider view"},
        {"path": f"{_GONE}::ProviderView", "kind": "symbol", "summary": "provider view"},
        {"path": _NAMED, "kind": "file", "summary": "credentials panel"},
    ])
    # The describing agent no longer sees the file or its symbol.
    code_graph.describe_code(db, project_id=pid, nodes=[],
                             stale=[_GONE, f"{_GONE}::ProviderView"])
    db.close()

    dry = decompose(client, auth, prd["id"])
    s1 = {p["section"]: p for p in dry["proposals"]}["7. S1 — Per-job decider resolution"]
    assert _NAMED in s1["touchpoints"]
    assert _GONE not in s1["touchpoints"]
    assert not any(t.startswith("web/src/features/provider") for t in s1["touchpoints"])


def test_a_fresh_symbol_keeps_its_file():
    """`gone` is files with no live node at all, so a stale symbol does not drop its file."""
    nodes = [
        SimpleNamespace(path="a/b.py", fresh=True),
        SimpleNamespace(path="a/b.py::old", fresh=False),
        SimpleNamespace(path="a/c.py", fresh=False),
    ]
    live, gone = prd_svc._live_nodes(nodes)
    assert [n.path for n in live] == ["a/b.py"]
    assert gone == {"a/c.py"}


# ── GRPH-2105: a command named in passing is not a command to create ──────────────────

_P109_REGISTRATION = (
    "Registration\n"
    "- **Accounts that weren't registered at sign-up (owner decision).** Existing accounts "
    "and the `start.sh` / `graphban init` operator account are registered when they accept "
    "the license at their next interactive sign-in (D3).\n"
)


def _p109_graph_nodes():
    return [
        SimpleNamespace(path=".cursor/plugins/graphban/plugin.json", kind="file",
                        name="plugin.json", summary="the cursor plugin manifest"),
        SimpleNamespace(path=".cursor/plugins/graphban/mcp.json", kind="file",
                        name="mcp.json", summary="the cursor plugin mcp config"),
        SimpleNamespace(path=".cursor/plugins/graphban/hooks.json", kind="file",
                        name="hooks.json", summary="the cursor plugin hooks"),
        SimpleNamespace(path="cli/src/graphban/init.py", kind="file", name="init.py",
                        summary="the graphban init command"),
        SimpleNamespace(path="start.sh", kind="file", name="start.sh",
                        summary="starts the stack and runs graphban init"),
    ]


def test_a_command_named_in_passing_places_nothing():
    """"The `start.sh` / `graphban init` operator account" says which account (P109)."""
    nodes = _p109_graph_nodes()
    assert prd_svc._resolve_named_things(nodes, _P109_REGISTRATION) == []


def test_a_command_named_in_passing_is_no_touchpoint_and_no_create(client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = f"# P109\n\n## {_P109_REGISTRATION}\n## Acceptance\n- accounts are registered\n"
    prd = client.post("/api/prds", json={"title": "P109", "body": body}, headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": n.path, "kind": n.kind, "name": n.name, "summary": n.summary}
        for n in _p109_graph_nodes()])
    db.close()

    dry = decompose(client, auth, prd["id"])
    reg = {p["section"]: p for p in dry["proposals"]}["Registration"]
    evidence = reg["touchpoint_evidence"]
    assert not any(t.startswith(".cursor/") for t in reg["touchpoints"]), reg["touchpoints"]
    assert "start.sh" not in reg["touchpoints"], evidence
    assert not any(e.get("create") for e in evidence), evidence
    assert not any(e.get("creates") == "graphban init" for e in evidence)
    assert dry["unowned_creates"] == []


def test_a_command_the_section_changes_still_places_its_file():
    """The control: "Add a `graphban init --json` flag" asks for a change to the command."""
    nodes = _p109_graph_nodes()
    placed = prd_svc._resolve_named_things(
        nodes, "Init output\nAdd a `graphban init --json` flag that prints the account.")
    assert [(path, create) for _o, path, _e, create in placed] == [
        ("cli/src/graphban/init.py", False)]
    # The command in the heading is the section's subject.
    placed = prd_svc._resolve_named_things(
        nodes, "The `graphban init` command\nIt prints the operator account.")
    assert [path for _o, path, _e, _c in placed] == ["cli/src/graphban/init.py"]


def test_a_new_command_is_created_beside_siblings_outside_dot_directories():
    """The dot-directory holds more `graphban` files, and is still never the home."""
    nodes = _p109_graph_nodes()
    created = prd_svc._resolve_named_things(
        nodes, "Doctor\nAdd the `graphban doctor` command, which checks the box.")
    assert [(path, create) for _o, path, _e, create in created] == [
        ("cli/src/graphban/doctor.py", True)]
    only_dot = [n for n in nodes if n.path.startswith(".cursor/")]
    assert prd_svc._resolve_named_things(
        only_dot, "Doctor\nAdd the `graphban doctor` command.") == []


def test_passing_mention_reads_the_phrase_not_the_sentence():
    """A change verb outside the noun phrase ("the server creates itself (the …)") does
    not make the command the thing being changed."""
    d2 = ("Scope\n- Accounts the server creates itself (the `start.sh` / `graphban init` "
          "operator, the demo seed) are exempt.")
    assert prd_svc._passing_mention(d2, "graphban init")
    assert prd_svc._passing_mention(d2, "start.sh")
    assert not prd_svc._passing_mention("S\nRun `graphban init` on the box.", "graphban init")
    assert not prd_svc._passing_mention(
        "S\nThe `graphban init` command gains a `--json` flag.", "graphban init")
    assert not prd_svc._passing_mention("S\nNothing here.", "graphban init")


# ── GRPH-2247: a command beside an existing package is that package's, never a create ──

_BENCH = "fleet/src/gbfleet/bench"


def _bench_graph_nodes():
    return [
        SimpleNamespace(path="fleet/src/gbfleet/cli.py", kind="file", name="cli.py",
                        summary="the gbfleet command line"),
        SimpleNamespace(path="fleet/src/gbfleet/spawn.py", kind="file", name="spawn.py",
                        summary="spawns fleet children"),
        SimpleNamespace(path=f"{_BENCH}/__init__.py", kind="file", name="__init__.py",
                        summary="the bench package"),
        SimpleNamespace(path=f"{_BENCH}/run.py", kind="file", name="run.py",
                        summary="runs one bench task"),
        SimpleNamespace(path=f"{_BENCH}/compare.py", kind="file", name="compare.py",
                        summary="compares two bench runs"),
    ]


def test_a_command_beside_an_existing_package_resolves_into_it():
    nodes = _bench_graph_nodes()
    placed = prd_svc._resolve_named_things(
        nodes, "Drain\nRun `gbfleet bench run --task <id>` once per idle tick.")
    assert [(path, create) for _o, path, _e, create in placed] == [(f"{_BENCH}/run.py", False)]
    # A subcommand the package holds no module for is the package's own.
    placed = prd_svc._resolve_named_things(
        nodes, "Quick\nRun `gbfleet bench quick` on a sample.")
    assert [(path, create) for _o, path, _e, create in placed] == [
        (f"{_BENCH}/__init__.py", False)]
    # The control: with no package, the command is still a create beside its siblings.
    bare = [n for n in nodes if not n.path.startswith(f"{_BENCH}/")]
    placed = prd_svc._resolve_named_things(
        bare, "Drain\nRun `gbfleet bench run --task <id>` once per idle tick.")
    assert [(path, create) for _o, path, _e, create in placed] == [
        ("fleet/src/gbfleet/bench.py", True)]


def test_a_package_is_never_proposed_beside_an_existing_module():
    nodes = [SimpleNamespace(path="fleet/src/gbfleet/bench.py", kind="file"),
             SimpleNamespace(path="fleet/src/gbfleet/cli.py", kind="file")]
    assert prd_svc._existing_module(nodes, "fleet/src/gbfleet", "bench", "run") == (
        "fleet/src/gbfleet/bench.py", "module")
    assert prd_svc._existing_module(nodes, "fleet/src/gbfleet", "quick") is None


def test_no_dependency_comes_from_a_create_beside_an_existing_package(client, auth,
                                                                      monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = ("# P113\n\n"
            "## Drain: one task per idle tick\n"
            "Run `gbfleet bench run --task <id>` once per idle tick.\n\n"
            "## Partial baselines\n"
            "Change `gbfleet bench run --task <id>` to keep a partial baseline.\n\n"
            "## Quick sample\n"
            "Run `gbfleet bench quick` on a sample of tasks.\n\n"
            "## Acceptance\n- the drain runs one task per idle tick\n"
            "- partial baselines are kept\n- the quick sample runs\n")
    prd = client.post("/api/prds", json={"title": "P113", "body": body}, headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": n.path, "kind": n.kind, "name": n.name, "summary": n.summary}
        for n in _bench_graph_nodes()])
    db.close()

    dry = decompose(client, auth, prd["id"])
    proposals = dry["proposals"]
    for p in proposals:
        assert "fleet/src/gbfleet/bench.py" not in p["touchpoints"], p["touchpoints"]
        assert not any(e.get("create") for e in p["touchpoint_evidence"]), p

    # No section waits on another through a create nobody proposed: before GRPH-2247,
    # "Partial baselines" and "Quick sample" each depended on "Drain" for `bench.py`.
    # A shared-file edge (GRPH-2751) is a different reason: those sections edit the
    # same bench module, so the later one may wait on the earlier.
    for p in proposals:
        for dep in p["depends_on"]:
            assert "shares files with" in (dep.get("why") or ""), (p["section"], dep)
            assert "bench.py" not in (dep.get("matched") or "")
            assert "create" not in (dep.get("why") or "").lower()
    assert dry["unowned_creates"] == []


def test_no_dependency_is_inferred_between_sections_naming_one_package():
    """The dependency half alone, so a sabotage of the package check fails it on its own."""
    nodes = _bench_graph_nodes()
    for text in ("Drain\nRun `gbfleet bench run --task <id>` once per idle tick.",
                 "Quick\nRun `gbfleet bench quick` on a sample."):
        creates: dict[str, str] = {}
        prd_svc._resolve_named_things(nodes, text, creates=creates)
        assert creates == {}


# ── GRPH-2424: a root-level file the section backticks is a touchpoint ────────────────

_P123_TRIAL = (
    "Trial path in the docs\n"
    "README.md and docs/getting-started.md lead with the two-command trial: install "
    "`gban`, then run `gban trial`. The longer self-host path moves below it.\n\n"
    "Touches: `README.md`, `docs/getting-started.md`, `docs/self-host.md`, "
    "`docs/cli-reference.md`, `cli/src/graphban/trial.py`, `cli/tests/test_trial.py`, "
    "`web/src/features/onboarding/TrialCard.tsx`, `backend/app/routers/trial.py`\n"
)


def _p123_graph_nodes():
    # A graph that described code only: no node for README.md, and a nested README too.
    return [
        SimpleNamespace(path="cli/src/graphban/trial.py", kind="file", name="trial.py",
                        summary="the gban trial command"),
        SimpleNamespace(path="backend/app/routers/trial.py", kind="file", name="trial.py",
                        summary="trial routes"),
        SimpleNamespace(path="web/README.md", kind="doc", name="README.md",
                        summary="the web app readme"),
    ]


def test_a_root_file_in_the_touches_line_is_proposed(client, auth, monkeypatch):
    """P123's "Trial path in the docs" lost `README.md`; the seven paths with a `/` stayed."""
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = (f"# P123\n\n## {_P123_TRIAL}\n## Acceptance\n"
            "- README.md and getting-started.md lead with the two-command trial\n")
    prd = client.post("/api/prds", json={"title": "P123", "body": body}, headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": n.path, "kind": n.kind, "name": n.name, "summary": n.summary}
        for n in _p123_graph_nodes()])
    db.close()

    dry = decompose(client, auth, prd["id"])
    trial = {p["section"]: p for p in dry["proposals"]}["Trial path in the docs"]
    assert "README.md" in trial["touchpoints"], trial["touchpoints"]
    assert "web/README.md" not in trial["touchpoints"], trial["touchpoints"]
    evidence = {e["path"]: e["evidence"] for e in trial["touchpoint_evidence"]}
    assert evidence["README.md"].startswith("path `README.md` named in the section"), evidence


def test_a_root_file_a_change_sentence_names_is_named():
    """Without a `Touches:` line: a change verb in its sentence, and no graph node."""
    assert prd_svc._named_root_files(
        "Docs\nUpdate `README.md` so it leads with the trial.", []) == ["README.md"]
    # GRPH-2105 stands: a root file named in passing is not one the section changes.
    assert prd_svc._named_root_files(_P109_REGISTRATION, _p109_graph_nodes()) == []
    # A bare name the graph holds only deeper is that file's name, not a root file.
    nested = [SimpleNamespace(path="backend/app/services/memory.py", kind="file",
                              name="memory.py", summary="memory")]
    assert prd_svc._named_root_files("Memory\nChange `memory.py` to decide.", nested) == []


def test_a_dotted_identifier_in_a_change_sentence_is_not_a_root_file():
    """The bounce: `token not in deeper` took any dotted token in a change sentence."""
    prose = ("Sign-off status\nChange `item.status` to done when a reviewer signs off. "
             "Update `v1.2`, `e.g`, `foo.py`, `response.json` and `self.cfg` too.")
    assert prd_svc._named_root_files(prose, []) == []
    # A doc, config or script extension is a file with no graph node to say so.
    assert prd_svc._named_root_files(
        "Pins\nUpdate `pyproject.toml` and fix `docker-compose.yml`.", []) == [
            "pyproject.toml", "docker-compose.yml"]
    # Another extension is a root file only where the graph holds one at the root.
    root = [SimpleNamespace(path="package.json", kind="file", name="package.json",
                            summary="workspace manifest")]
    assert prd_svc._named_root_files("Scripts\nUpdate `package.json`.", root) == [
        "package.json"]
    assert prd_svc._named_root_files("Scripts\nUpdate `package.json`.", []) == []
    # A bare name whose full path the section also writes is that path's file.
    assert prd_svc._named_root_files(
        "Docs\nUpdate `docs/getting-started.md`. Then `getting-started.md` gains a "
        "section.", []) == []


def test_the_touches_line_takes_a_root_file_of_any_extension():
    """The line lists paths, so it is read more loosely than prose; a version is no file."""
    assert prd_svc._named_root_files(
        "Build\nTouches: `README.md`, `web/package.json`, `package.json`, `v1.2`\n",
        []) == ["README.md", "package.json"]


def test_decompose_does_not_propose_an_attribute_or_a_version(client, auth, monkeypatch):
    """The reviewer's repro at b0c088a5e: `item.status` came back as a touchpoint."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = ("# Sign-off\n\n## Sign-off status\n"
            "Change `item.status` to done when a reviewer signs off, in "
            "`backend/app/services/items.py`. Update `README.md` for `v1.2`.\n\n"
            "## Acceptance\n- a signed-off item reads done\n")
    prd = client.post("/api/prds", json={"title": "Sign-off", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    status = {p["section"]: p for p in dry["proposals"]}["Sign-off status"]
    assert "item.status" not in status["touchpoints"], status["touchpoints"]
    assert "v1.2" not in status["touchpoints"], status["touchpoints"]
    assert "backend/app/services/items.py" in status["touchpoints"], status["touchpoints"]
    assert "README.md" in status["touchpoints"], status["touchpoints"]


# A root doc backticked where no change verb shares its sentence: the section says where
# something is written down, and changes nothing there.
_NO_CHANGE_VERB = (
    "Background on the trial is in `README.md`.",
    "Operators read `README.md` today.",
)


def test_a_root_doc_in_a_sentence_with_no_change_verb_is_not_named():
    """The second bounce: dropping the `_CHANGE_CUE` check left every test green."""
    root = [SimpleNamespace(path="README.md", kind="doc", name="README.md",
                            summary="the repository readme")]
    for sentence in _NO_CHANGE_VERB:
        # With no graph node, and with one at the root: the extension or the node says it
        # is a file, and only a change verb in its sentence says the section changes it.
        assert prd_svc._named_root_files(f"## Why\n{sentence}", []) == [], sentence
        assert prd_svc._named_root_files(f"## Why\n{sentence}", root) == [], sentence
    # The verb must be in the token's own sentence: one in the next sentence is about
    # another file.
    assert prd_svc._named_root_files(
        "Why\nBackground on the trial is in `README.md`. Update `pyproject.toml` to pin "
        "the CLI.", []) == ["pyproject.toml"]
    # The same doc with a change verb in its sentence is named, so the cases above are
    # empty for the missing verb and for no other reason.
    assert prd_svc._named_root_files(
        "Why\nRewrite `README.md` so operators read the trial first.", []) == ["README.md"]


def test_decompose_does_not_propose_a_root_doc_no_change_verb_names(client, auth,
                                                                   monkeypatch):
    """Through the caller: a dry decompose proposes the changed file and not the doc."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = ("# Trial\n\n## Why the trial\n"
            f"{' '.join(_NO_CHANGE_VERB)} "
            "Update `cli/src/graphban/trial.py` to print the next step.\n\n"
            "## Acceptance\n- the trial prints its next step\n")
    prd = client.post("/api/prds", json={"title": "Trial", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    why = {p["section"]: p for p in dry["proposals"]}["Why the trial"]
    assert "cli/src/graphban/trial.py" in why["touchpoints"], why["touchpoints"]
    assert "README.md" not in why["touchpoints"], why["touchpoints"]
    assert "README.md" not in {e["path"] for e in why["touchpoint_evidence"]}, why


# ── GRPH-2433: a clause-less Decisions section the other sections build is framing ─────

_P123_SHAPED = (
    "# Adopt\n\n## Problem\n\nTrying the tool takes several commands and nothing backs out.\n\n"
    "## Decisions\n\nOwner, 2026-12-11:\n"
    "- Undo restores the repo files to what the manifest holds.\n"
    "- Plan and apply sets every adopted rule to observe.\n\n"
    "## Plan and apply\n\n`gban adopt --apply` writes the manifest and applies rules in "
    "observe mode.\n\nTouches: `cli/src/gban/adopt.py`.\n\n"
    "## Undo\n\n`gban adopt --undo` reads the newest manifest and reverses it.\n\n"
    "Touches: `cli/src/gban/adopt.py`.\n\n"
    "## Acceptance\n\n"
    "- Plan and apply: every rule the adopt applies is in observe mode.\n"
    "- Undo: after adopt then undo every repo file is byte-identical to before.\n"
)


def _proposed_sections(client, auth, body):
    prd = client.post("/api/prds", json={"title": "Adopt", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    return dry, {p["section"]: p for p in dry["proposals"]}


def test_a_clauseless_decisions_section_others_build_is_not_proposed(client, auth):
    dry, by = _proposed_sections(client, auth, _P123_SHAPED)
    assert "Decisions" not in by
    assert {"Plan and apply", "Undo"} <= set(by)
    assert dry["framing_carried"] == ["Decisions"]
    # Its text travels with the items that build it, as Problem does.
    assert "Undo restores the repo files" in by["Undo"]["description"]
    assert "Decisions" not in dry["no_acceptance"]


def test_a_decisions_section_with_its_own_clause_is_still_proposed(client, auth):
    body = _P123_SHAPED + "- Decisions: the owner's decisions are each recorded.\n"
    dry, by = _proposed_sections(client, auth, body)
    assert "Decisions" in by
    assert dry["framing_carried"] == []


# ── GRPH-2529: a path named in the section that is not in this repository ─────────────

_P129_SECTION = "Wire contract and test fake"


def _p129(client, auth, monkeypatch, text):
    """A section naming another repository's `docs/contract.md`, on a graph that walked docs/."""
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = (f"# P129\n\n## {_P129_SECTION}\n{text}\n\n"
            "## Acceptance\n- the fake speaks the wire contract\n")
    prd = client.post("/api/prds", json={"title": "P129", "body": body}, headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            {"path": "docs/api-reference.md", "kind": "doc", "summary": "the API reference"},
            {"path": "backend/app/services/control.py", "kind": "file",
             "summary": "the control-plane client"},
        ])
    finally:
        db.close()
    dry = decompose(client, auth, prd["id"])
    return {p["section"]: p for p in dry["proposals"]}[_P129_SECTION]


def test_a_named_path_not_in_this_repository_is_unresolved_not_a_touchpoint(
        client, auth, monkeypatch):
    """P129: graphban-control's `docs/contract.md` came back as a touchpoint.

    Sabotage: accepting every named path (dropping the `_not_in_repo` branch) proposes it.
    """
    s = _p129(client, auth, monkeypatch,
              "The client in `backend/app/services/control.py` follows graphban-control's "
              "`docs/contract.md` and updates `docs/api-reference.md`.")
    assert "docs/contract.md" not in s["touchpoints"], s["touchpoint_evidence"]
    assert "docs/contract.md (not in this repository)" in s["unresolved_nouns"], s
    # A described path the section names is still proposed.
    assert "backend/app/services/control.py" in s["touchpoints"]
    assert "docs/api-reference.md" in s["touchpoints"]


def test_a_named_path_the_section_creates_is_proposed_as_a_create(client, auth, monkeypatch):
    s = _p129(client, auth, monkeypatch,
              "Change `backend/app/services/control.py` and write a new "
              "`docs/contract.md` describing the wire.")
    by = {e["path"]: e for e in s["touchpoint_evidence"]}
    assert by["docs/contract.md"]["create"] is True, by
    assert not any("not in this repository" in n for n in s["unresolved_nouns"])


def test_a_named_path_in_a_tree_the_graph_never_walked_is_still_proposed(
        client, auth, monkeypatch):
    """The graph describes nothing under `cli/`, so it cannot say the file is absent."""
    s = _p129(client, auth, monkeypatch,
              "Change `backend/app/services/control.py` and `cli/src/gban/control.py`.")
    assert "cli/src/gban/control.py" in s["touchpoints"], s["touchpoint_evidence"]
    by = {e["path"]: e for e in s["touchpoint_evidence"]}
    assert by["cli/src/gban/control.py"]["create"] is False


def test_not_in_repo_reads_the_walked_directory_and_edges():
    live = {"docs/api-reference.md", "backend/app/x.py"}
    walked = {"docs", "backend/app"}
    assert prd_svc._not_in_repo("docs/contract.md", live, walked, [])
    assert not prd_svc._not_in_repo("cli/a.py", live, walked, [])
    # An edge to it says something in this repository uses the file.
    edge = SimpleNamespace(src="backend/app/x.py", dst="docs/contract.md")
    assert not prd_svc._not_in_repo("docs/contract.md", live, walked, [edge])
    # A directory with a file under it is here.
    assert not prd_svc._not_in_repo("backend/app/", live, {"backend"}, [])
    # A directory written with its `/` may hold only files the mapper skips.
    assert not prd_svc._not_in_repo("docs/design/", live, walked, [])


# The bounce at af33470b3: `gban codemap` never describes a lockfile or a binary, so a
# tracked one in a walked directory has no node. This repo tracks `backend/uv.lock`,
# `cli/uv.lock` and `docs/design/**/*.png`.

def test_a_file_the_mapper_skips_is_never_called_absent():
    live = {"docs/api-reference.md", "backend/pyproject.toml", "dist-release/notes.md"}
    walked = {"docs", "backend", "dist-release"}
    for path in ("docs/logo.png", "backend/uv.lock", "docs/Spec.PDF", "backend/go.sum",
                 "dist-release/manifest.json"):
        assert prd_svc._mapper_skips(path), path
        assert not prd_svc._not_in_repo(path, live, walked, []), path
    for path in ("docs/contract.md", "backend/app.py", "backend/locks.lock"):
        assert not prd_svc._mapper_skips(path), path
    # The control: a describable file beside them is still read as absent.
    assert prd_svc._not_in_repo("backend/settings.toml", live, walked, [])


def test_a_lockfile_and_an_image_in_a_walked_directory_are_still_proposed(
        client, auth, monkeypatch):
    """The reviewer's repro. Sabotage: dropping `_mapper_skips` from `_not_in_repo` fails."""
    s = _p129(client, auth, monkeypatch,
              "Change `backend/app/services/control.py`, replace `docs/logo.png` and "
              "update `backend/app/services/uv.lock`.")
    by = {e["path"]: e for e in s["touchpoint_evidence"]}
    for path in ("docs/logo.png", "backend/app/services/uv.lock"):
        assert path in s["touchpoints"], (path, s["touchpoint_evidence"])
        assert by[path]["create"] is False, by[path]
    assert not any("not in this repository" in n for n in s["unresolved_nouns"]), s


def test_the_mapper_skip_rule_matches_the_cli():
    """prds.py mirrors `skipped` in cli/src/gban/codemap.py; the server cannot import it."""
    import ast
    import pathlib

    import pytest

    source = pathlib.Path(__file__).resolve().parents[2] / "cli/src/gban/codemap.py"
    if not source.exists():
        pytest.skip("the CLI source is not in this checkout")
    cli = {}
    for node in ast.parse(source.read_text()).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in {"SKIP_PREFIXES", "LOCKFILES", "BINARY_SUFFIXES"}:
            cli[node.targets[0].id] = ast.literal_eval(node.value)
    assert tuple(cli["SKIP_PREFIXES"]) == prd_svc.MAPPER_SKIP_PREFIXES
    assert set(cli["LOCKFILES"]) == prd_svc.MAPPER_LOCKFILES
    assert set(cli["BINARY_SUFFIXES"]) == prd_svc.MAPPER_BINARY_SUFFIXES


def test_a_create_is_only_a_path_the_graph_shows_is_not_here(client, auth, monkeypatch):
    """A test file or a "new" beside a path the graph cannot speak for is `create: false`.

    `backend/tests/` and `cli/` are not described in the fixture, so the files may exist.
    """
    s = _p129(client, auth, monkeypatch,
              "Change `backend/app/services/control.py`. The console fake is "
              "`backend/tests/project_sync_fake.py`. Add a new flag to `cli/src/gban/cli.py`.")
    by = {e["path"]: e for e in s["touchpoint_evidence"]}
    assert by["backend/tests/project_sync_fake.py"]["create"] is False, by
    assert by["cli/src/gban/cli.py"]["create"] is False, by
    # A test file in a directory the graph walked, with no node, is one the build writes.
    s = _p129(client, auth, monkeypatch,
              "Change `backend/app/services/control.py`; "
              "`backend/app/services/test_control.py` covers it.")
    by = {e["path"]: e for e in s["touchpoint_evidence"]}
    assert by["backend/app/services/test_control.py"]["create"] is True, by


def test_says_to_create_needs_the_path_to_be_the_new_thing():
    says = prd_svc._says_to_create
    assert says("Write a new `docs/contract.md` describing the wire.", "docs/contract.md")
    assert says("Create the migration in `backend/alembic/versions/0042_x.py`.",
                "backend/alembic/versions/0042_x.py")
    assert says("The page lives in `web/src/Foo.tsx` (new).", "web/src/Foo.tsx")
    assert says("`docs/contract.md` does not exist yet.", "docs/contract.md")
    # The new thing goes into, or follows, the path: the path is not what is made.
    assert not says("Adds a field to `docs/contract.md`.", "docs/contract.md")
    assert not says("A new fake against graphban-control's `docs/contract.md`.",
                    "docs/contract.md")
    # A cue in another sentence is about something else.
    assert not says("A new record. It follows `docs/contract.md`.", "docs/contract.md")


def test_p129s_own_section_does_not_propose_the_other_repositorys_contract(
        client, auth, monkeypatch):
    """The section as GRPH-P129 v1.1 has it, on a graph that walked `docs/`."""
    s = _p129(client, auth, monkeypatch, (
        "The console's new rules are GBC-P30. Its contract is not yet on graphban-control "
        "`origin/main` `docs/contract.md`, which still describes the home-box rules "
        "(GBC-171). Box work is built against the contract as written there once GBC-P30 "
        "lands, and the box's test fake enforces the console's shapes (field names, status "
        "codes, error `detail` strings) as that document states them, not shapes the box "
        "chose.\n\n"
        "Box code today: the console fake is `backend/tests/project_sync_fake.py`; the "
        "console client is `backend/app/services/project_sync_client.py`."))
    assert "docs/contract.md" not in s["touchpoints"], s["touchpoint_evidence"]
    assert "docs/contract.md (not in this repository)" in s["unresolved_nouns"], s
    assert "backend/tests/project_sync_fake.py" in s["touchpoints"], s["touchpoint_evidence"]


# ── GRPH-2680: a web-only PRD's sections get web touchpoints, and an unchanged
# read path does not. Sabotage is in propose_touchpoints, not the helpers: drop
# the unchanged `continue`, the `_described_web_components` call, or the framing
# fallback after search, and the matching test here goes red.


_MD = "web/src/lib/markdown.tsx"
_EDITOR = "web/src/features/prds/PrdEditorView.tsx"
_ASSISTANT = "web/src/features/assistant/AssistantPanel.tsx"
_GET_PRD_FILE = "backend/app/routers/prds.py"
_GET_DOC_FILE = "backend/app/services/documents.py"
_READ_ONLY_PLACEMENTS = (
    _GET_PRD_FILE,
    _GET_DOC_FILE,
    f"{_GET_PRD_FILE}::get_prd",
    f"{_GET_DOC_FILE}::get_document",
)


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe_prd(prd_id, nodes):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd_id).project_id
    code_graph.describe_code(db, project_id=pid, nodes=nodes)
    db.close()


def _p2_graph():
    """The live names GRPH-P2's prose uses, plus the tools Diagram blocks only reads."""
    return [
        {"path": _MD, "kind": "file", "name": "markdown renderer",
         "summary": ("A dependency-free markdown renderer used by the PRD editor "
                      "preview and the docs overlay.")},
        {"path": _EDITOR, "kind": "file", "name": "PRD editor",
         "summary": ("The markdown editor with live preview, AI commands, the "
                      "draft/review/approved workflow, item linking, version history "
                      "with diff, and the coverage panel that shows per-section task "
                      "rollup and triggers decompose.")},
        {"path": _ASSISTANT, "kind": "file", "name": "AssistantPanel.tsx",
         "summary": ("AL-175: the in-app assistant, scoped to one item or PRD. "
                      "Streams a turn over SSE and")},
        {"path": f"{_GET_PRD_FILE}::get_prd", "kind": "symbol", "name": "get_prd",
         "summary": "read a PRD"},
        {"path": f"{_GET_DOC_FILE}::get_document", "kind": "symbol", "name": "get_document",
         "summary": "read a document"},
    ]


def _by_section(dry):
    return {p["section"]: p for p in dry["proposals"]}


def _web(proposal):
    return [e for e in proposal["touchpoint_evidence"] if str(e["path"]).startswith("web/")]


def _assert_web(proposal):
    web = _web(proposal)
    assert web, (proposal["section"], proposal["touchpoints"], proposal.get("blocker"))
    assert all(e.get("evidence") for e in web), web
    assert "no touchpoints" not in (proposal.get("blocker") or ""), proposal["section"]


def _assert_not_a_read_path(proposal):
    paths = set(proposal["touchpoints"]) | {e["path"] for e in proposal["touchpoint_evidence"]}
    bad = [p for p in paths if p in _READ_ONLY_PLACEMENTS
           or p.endswith("::get_prd") or p.endswith("::get_document")]
    assert not bad, (proposal["section"], bad, proposal["touchpoint_evidence"])


def test_sections_that_describe_web_components_get_web_touchpoints(
        client, auth, monkeypatch):
    """Framing names a web file; sections name components the graph already describes.

    Sabotage: delete the `_described_web_components` call in `propose_touchpoints`.
    The framing fallback still offers markdown.tsx, and this test stays red because
    the PRD editor and the assistant are the files the sections describe.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws headings and nothing else.\n\n"
        "## Editing as text\n\n"
        "In the PRD editor, a diagram block opens beside a live preview.\n\n"
        "## Chat editing\n\n"
        "The in-app assistant (the panel scoped to an item or PRD) proposes the change.\n\n"
        "## Acceptance\n"
        "- the PRD editor shows the preview\n"
        "- the assistant proposes a card\n"
    )
    prd = client.post("/api/prds", json={"title": "Web components", "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], _p2_graph())
    dry = decompose(client, auth, prd["id"])
    by = _by_section(dry)
    assert set(by) == {"Editing as text", "Chat editing"}, list(by)
    assert dry["no_touchpoints"] == []
    editing, chat = by["Editing as text"], by["Chat editing"]
    _assert_web(editing)
    _assert_web(chat)
    assert _EDITOR in editing["touchpoints"], editing["touchpoint_evidence"]
    assert any("PRD editor" in e["evidence"] for e in editing["touchpoint_evidence"])
    assert _ASSISTANT in chat["touchpoints"], chat["touchpoint_evidence"]
    assert any("in-app assistant" in e["evidence"] for e in chat["touchpoint_evidence"])


def test_an_unchanged_read_path_is_not_proposed(client, auth, monkeypatch):
    """`read through get_prd, with no new storage` is not a file to change.

    The same tools, named as a change, still place the file that defines them.
    Sabotage: delete the unchanged `continue` in `propose_touchpoints`.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws the body.\n\n"
        "## Diagram blocks\n\n"
        "Diagrams are read through `get_prd` and `get_document`, with no new storage. "
        "The shared Markdown component draws both kinds.\n\n"
        "## Acceptance\n- a diagram renders\n"
    )
    prd = client.post("/api/prds", json={"title": "Unchanged read", "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], _p2_graph())
    dry = decompose(client, auth, prd["id"])
    diagram = _by_section(dry)["Diagram blocks"]
    _assert_web(diagram)
    assert _MD in diagram["touchpoints"], diagram["touchpoint_evidence"]
    _assert_not_a_read_path(diagram)
    assert dry["no_touchpoints"] == []

    changed = (
        "# Read\n\n"
        "## The reader\n\n"
        "Change `get_prd` so a diagram is part of the body it returns.\n\n"
        "## Acceptance\n- get_prd returns the diagram\n"
    )
    prd = client.post("/api/prds", json={"title": "Change the read", "body": changed},
                      headers=auth).json()
    _describe_prd(prd["id"], _p2_graph())
    dry = decompose(client, auth, prd["id"])
    reader = _by_section(dry)["The reader"]
    assert f"{_GET_PRD_FILE}::get_prd" in reader["touchpoints"], reader["touchpoint_evidence"]


# GRPH-P2 v1.0, verbatim (`get_prd GRPH-P2`, body_hash 658ca5f1b2f27675).
_P2_BODY = """## Problem

Specs in Graphban are text only. A PRD, the preamble, a contract or a reference document can describe a logic flow, a data flow, an infrastructure layout or a user flow only in prose. The shared renderer (`web/src/lib/markdown.tsx`) draws headings, lists, code fences and emphasis, and nothing else, so a Mermaid block an agent writes today shows as raw code. Readers rebuild the picture in their heads, reviewers cannot see whether the flow a PRD describes matches its acceptance, and a person sketching an idea has nowhere to put the sketch.

A picture kept outside the spec (a whiteboard photo, a separate drawing tool) has the opposite problem: agents cannot read it, it is not covered by the body hash, and it goes stale without anyone noticing.

## Goals

- A spec can carry structured diagrams (flowchart, sequence, state, ER, user journey, architecture) as Mermaid text, rendered wherever specs are read.
- A spec can carry freeform sketches (shapes, arrows, text placed anywhere) in the same spirit as the Ideas board, stored as text.
- A diagram node can cite something real in the project (a code path, an item, a PRD section, a Stack component), and a diagram whose citation no longer resolves says so.
- A person can edit a diagram three ways: as text, in a visual editor, or by asking the in-app assistant in chat. Agents edit the same text through the existing tools.
- A diagram that cannot be drawn says so and shows its source. It never renders as an empty box.

## Non-goals

- Pixel-precise layout control for Mermaid diagrams. Mermaid lays them out; the visual editor changes structure, not positions.
- Importing from or exporting to other drawing tools.
- Building the Ideas board itself. The sketch format is the one the board will use when it is built.
- Diagrams as acceptance. Decompose and sign-off read only `## Acceptance`; a diagram illustrates a section, it does not replace its acceptance list.
- Real-time co-editing of one diagram by several people at once.

## Diagram blocks

A Mermaid diagram is a fenced block (` ```mermaid `) inside a document body. A freeform sketch is a fenced block (` ```sketch `) holding a text scene. The sketch block holds a JSON scene with two arrays: `shapes`, each with id, kind (rectangle, ellipse, diamond, text or freehand), x, y, w, h, label and style, and `arrows`, each with from, to and an optional label, where from and to are shape ids. A custom scene is used because Mermaid lays out its own diagrams and a freeform sketch needs positions, and raw SVG is neither editable by meaning nor safe to render as-is. Both kinds live in the body, so they are covered by the body hash, frozen with an approved baseline, versioned with the document and read by agents through `get_prd` and `get_document` with no new storage.

Every surface that renders a body through the shared Markdown component draws both kinds: PRD bodies, the Spec reader (preamble, design-set constraints, reference documents, contracts) and item descriptions.

## Citations

A node label in either kind may carry citation tokens of the form `@code:<path>`, `@item:<id>`, `@prd:<id>#<section heading>` and `@stack:<component>`. A rendered citation links to that thing in the app. A citation that does not resolve on the box (a moved file in the code graph, a missing item, a renamed section, a removed component) is drawn marked as unresolved with the reason, and the document lists its unresolved citations above the diagram. Unresolved is never shown as resolved.

A diagram renders at once with each citation shown as checking, and all of a document's citations are resolved in one batched request. A request that fails marks each citation as could not check, which is distinct from unresolved and never shown as resolved. There is no per-page budget: one request per document, however many diagrams it holds.

## Rendering and failure states

Diagrams render in the browser. The Mermaid renderer is loaded only when a page holds a Mermaid block. Rendering runs in Mermaid's strict security mode: no HTML labels, no click callbacks, no script. A sketch is drawn as SVG from its scene with every label escaped.

A block that does not parse is shown as its source with a line saying it did not render and the parser's reason. A renderer that fails to load says so. A block with no content says it is empty. None of these is drawn as a blank diagram.

## Editing as text

In any editor that edits a document body (the PRD editor, the preamble editor), a diagram block can be opened beside a live preview that redraws as the text changes and shows the parse error in place when it does not parse. Saving writes the body as today.

## Visual editor

Opening a diagram block offers a visual editor. For a Mermaid flowchart, state or ER diagram it adds, renames and deletes nodes and edges and changes a node's shape; layout stays automatic. Diagram types the visual editor does not support open in the text editor with a note saying so. For a sketch it is a freeform canvas: place, move, resize and style shapes, draw arrows that stay attached when shapes move, freehand lines, and text. Both write back to the block's text, and only to that block.

A diagram block is open in one mode at a time, text or visual, and switching modes re-parses the current text. A block the visual editor cannot parse opens in the text editor with a note, as an unsupported type does. The visual editor keeps node ids and leaves every line it did not change byte for byte, and the round-trip test asserts the exact expected text, not an equivalent render.

## Chat editing

The in-app assistant (the panel scoped to an item or PRD) can create or change a diagram on request ("add the retry path", "turn this sketch into a flowchart"). It proposes the change as an approve/reject card showing the diagram before and after and the text diff, under the existing propose-then-approve guarantee: nothing changes until a person approves. Converting a sketch to Mermaid (or back) is a proposal like any other.

## Approved specs

A diagram in an approved PRD is part of its frozen baseline. Every editor, visual and chat included, refuses to change it and says the PRD needs a rebaseline, linking to that action, rather than failing silently or editing a copy.

## Acceptance

### Diagram blocks
- The shared Markdown component renders a ` ```mermaid ` block as a diagram and a ` ```sketch ` block as an SVG drawing. A component test renders one of each in a PRD body, an item description and a Spec reader document.
- A sketch scene with rectangle, ellipse, diamond, text and freehand shapes and labelled arrows round-trips: parse, render and serialise back to identical text. A unit test asserts it.
- A sketch block whose JSON is missing `shapes`, names an unknown kind, or has an arrow whose from or to is not a shape id renders as its source with the reason it did not render. A test asserts each.

### Citations
- `@code:`, `@item:`, `@prd:…#…` and `@stack:` tokens in a node label render as links to the matching app route. A test asserts each.
- A citation that does not resolve renders marked unresolved with its reason, and the document lists it above the diagram. A test with one resolving and one missing citation of each kind asserts both.
- A document with several diagrams resolves all its citations in one request, and the diagrams draw before that request answers, with citations shown as checking. A test counts the requests and asserts the checking state.
- When the resolve request fails, every citation shows could not check, none shows resolved or unresolved. A test asserts it, and a sabotage that treats a failed request as resolved fails it.

### Rendering and failure states
- A Mermaid block that does not parse renders its source plus "did not render" and the parser's reason, never an empty element. A test asserts it, and a sabotage that renders nothing on error fails it.
- The Mermaid renderer is not in the main bundle and loads only on a page with a Mermaid block. A build test asserts the main chunk does not contain it.
- Mermaid runs with strict security: a block containing an HTML label, a click callback or a script tag renders none of them. A test asserts it.

### Editing as text
- Opening a diagram block in the PRD editor shows the text beside a preview that redraws on change and shows the parse error in place. A component test asserts redraw and error.

### Visual editor
- For a Mermaid flowchart, adding a node, renaming it, connecting it and deleting an edge in the visual editor writes the exact expected Mermaid text into that block, keeps existing node ids and unchanged lines byte for byte, and changes no other byte of the body. A test asserts the resulting body byte for byte.
- A diagram type the visual editor does not support opens in the text editor with a note naming the type. A test asserts it.
- A Mermaid block the visual editor cannot parse opens in the text editor with a note saying so. A test asserts it.
- A block is open in one mode at a time, and switching from text to visual re-parses the current text. A test edits in text, switches, and asserts the visual editor shows the edit.
- For a sketch, moving a shape keeps its arrows attached and writes the new position into the scene text. A test asserts the scene.

### Chat editing
- An assistant reply that changes a diagram arrives as an approve/reject card with before and after renders and the text diff, and the body is unchanged until approval. A test asserts the body hash before and after approve and reject.
- A request to convert a sketch to a Mermaid flowchart produces a proposal whose Mermaid text has a node per shape and an edge per arrow. A test with a fixed assistant reply asserts the proposal shape.

### Approved specs
- On an approved PRD, the text editor, the visual editor and an approved chat proposal each refuse to change a diagram and name the rebaseline action. A test asserts all three and that the body hash is unchanged.
"""


def test_grph_p2_body_is_the_ledger_body():
    assert prd_svc.body_hash(_P2_BODY) == "658ca5f1b2f27675"


def test_grph_p2_body_proposes_a_web_touchpoint_for_every_section(
        client, auth, monkeypatch):
    """The dry run that filed GRPH-2680, on the body it was filed from.

    Six sections came back blocked with "no touchpoints", and Diagram blocks
    proposed the files that define `get_prd` and `get_document` because the
    sentence says those tools already read the body. Search is silenced: the
    graph's names and the framing path are the signal.

    Sabotage: delete the framing fallback after search. Citations, Rendering,
    Visual editor and Approved specs name no component the graph labels, so
    they come back with no web file.
    """
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P2 real", "body": _P2_BODY},
                      headers=auth).json()
    _describe_prd(prd["id"], _p2_graph())
    dry = decompose(client, auth, prd["id"])
    by = _by_section(dry)
    expect = {
        "Diagram blocks", "Citations", "Rendering and failure states",
        "Editing as text", "Visual editor", "Chat editing", "Approved specs",
    }
    assert set(by) == expect, list(by)
    assert dry["no_touchpoints"] == []
    for section, proposal in by.items():
        _assert_web(proposal)
        for sub in proposal.get("sub_items") or []:
            assert sub.get("touchpoints"), (section, sub.get("heading"), sub.get("blocker"))
            assert "no touchpoints" not in (sub.get("blocker") or ""), (section, sub.get("heading"))
    diagram = by["Diagram blocks"]
    assert _MD in diagram["touchpoints"], diagram["touchpoint_evidence"]
    _assert_not_a_read_path(diagram)


# ── GRPH-2712: a library, a request the box resolves, and a sibling test are
# touchpoints; a caller list that omits a placed file adds to it, on every piece.


_MANIFESTS = [
    {"path": "web/package.json", "kind": "config", "name": "package.json",
     "summary": "The web package manifest."},
    {"path": "web/pnpm-lock.yaml", "kind": "config", "name": "pnpm-lock.yaml",
     "summary": "The web lockfile."},
]
_MD_TEST = {
    "path": "web/src/lib/markdown.test.tsx", "kind": "file", "name": "markdown tests",
    "summary": "Tests the shared markdown renderer.",
}
_CLIENTS = [
    {"path": "web/src/lib/api.ts", "kind": "file", "name": "api",
     "summary": "The web client calls the box through this module."},
    {"path": "web/src/lib/queries.ts", "kind": "file", "name": "queries",
     "summary": "The web client's query hooks."},
]


def _decompose_body(client, auth, monkeypatch, body, title, extra_nodes=None):
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": title, "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], _p2_graph() + list(extra_nodes or []))
    return decompose(client, auth, prd["id"])


def test_a_web_section_that_adds_a_library_gets_the_manifest_and_lockfile(
        client, auth, monkeypatch):
    """Add the mermaid library: the web manifest and lockfile are touchpoints.

    Sabotage: skip the `_NEW_LIBRARY` branch in `_augment_touchpoints`. The
    section still places markdown.tsx and this test goes red.
    """
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws headings.\n\n"
        "## Diagram blocks\n\n"
        "The shared Markdown component draws a mermaid fence. Add the mermaid "
        "library so the fence renders as a diagram.\n\n"
        "## Acceptance\n- a mermaid fence renders\n"
    )
    dry = _decompose_body(client, auth, monkeypatch, body, "Library", _MANIFESTS)
    diagram = _by_section(dry)["Diagram blocks"]
    assert "web/package.json" in diagram["touchpoints"], diagram["touchpoint_evidence"]
    assert "web/pnpm-lock.yaml" in diagram["touchpoints"], diagram["touchpoint_evidence"]
    assert _MD in diagram["touchpoints"]


def test_citations_get_a_router_and_the_web_client(client, auth, monkeypatch):
    """GRPH-P2 Citations: one batched request is a router, and api.ts beside the web file.

    Sabotage: skip the `_BOX_REQUEST` branch. The section keeps markdown.tsx and
    this test goes red.
    """
    citations = next(text for title, text in prd_svc.section_bodies(_P2_BODY).items()
                     if title == "Citations")
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws headings.\n\n"
        f"## Citations\n\n{citations}\n\n"
        "## Acceptance\n"
        "- all of a document's citations resolve in one request\n"
    )
    dry = _decompose_body(client, auth, monkeypatch, body, "Citations", _CLIENTS)
    proposal = _by_section(dry)["Citations"]
    routers = [t for t in proposal["touchpoints"] if t.startswith("backend/app/routers")]
    assert routers, proposal["touchpoint_evidence"]
    assert "web/src/lib/api.ts" in proposal["touchpoints"], proposal["touchpoints"]
    assert "web/src/lib/queries.ts" in proposal["touchpoints"], proposal["touchpoints"]


def test_a_placed_source_file_keeps_its_sibling_test(client, auth, monkeypatch):
    """The graph describes markdown.test.tsx beside markdown.tsx, so the test is a touchpoint.

    Sabotage: skip the sibling loop in `_augment_touchpoints`. The source file
    stays and this test goes red.
    """
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws headings.\n\n"
        "## Diagram blocks\n\n"
        "The shared Markdown component draws both kinds.\n\n"
        "## Acceptance\n- a diagram renders\n"
    )
    dry = _decompose_body(client, auth, monkeypatch, body, "Sibling", [_MD_TEST])
    diagram = _by_section(dry)["Diagram blocks"]
    assert _MD in diagram["touchpoints"]
    assert "web/src/lib/markdown.test.tsx" in diagram["touchpoints"], diagram["touchpoint_evidence"]


def test_an_extra_path_is_added_on_the_parent_and_every_piece(client, auth, monkeypatch):
    """One extra path for a split section adds to the placed file, on every piece.

    Sabotage: revert the override to replace (`tps = given`, `add_mode` false).
    The parent loses markdown.tsx and this test goes red.
    """
    from app.db import SessionLocal

    extra = "web/src/vendor/mermaid.ts"
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws headings.\n\n"
        "## Diagram blocks\n\n"
        "The shared Markdown component draws a mermaid fence.\n\n"
        "The shared Markdown component draws a sketch fence too.\n\n"
        "## Acceptance\n"
        "### Diagram blocks\n"
        "- a mermaid fence renders\n"
        "- a sketch fence renders\n"
        "- a bad fence shows its source\n"
    )
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "Extra", "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], _p2_graph())
    db = SessionLocal()
    try:
        dry = prd_svc.decompose(
            db, prd_svc.get_prd(db, prd["id"]),
            touchpoints={"Diagram blocks": [extra]})
    finally:
        db.close()
    proposal = _by_section(dry)["Diagram blocks"]
    assert proposal["sub_items"], proposal.get("split_refused")
    assert _MD in proposal["touchpoints"], proposal["touchpoint_evidence"]
    assert extra in proposal["touchpoints"], proposal["touchpoints"]
    for sub in proposal["sub_items"]:
        assert _MD in sub["touchpoints"], (sub["heading"], sub["touchpoints"])
        assert extra in sub["touchpoints"], (sub["heading"], sub["touchpoints"])


def test_manifest_and_sibling_test_come_from_code_nodes_when_the_disk_is_empty(
        client, auth, monkeypatch, tmp_path):
    """A deployed image has no checkout. `_REPO_ROOT` points at an empty directory.

    The manifest, `markdown.test.tsx` and `backend/tests/test_widgets*.py` are
    described nodes, and those are the touchpoints. `test_other.py` is a node
    that is not a sibling. A disk read (`_on_disk`) is a failure: the box this
    bug was found on has no `web/` and no `backend/tests`.

    Sabotage: pass `[]` as the nodes of `_augment_touchpoints` from
    `propose_touchpoints`. The described files disappear and this test goes red.
    """
    monkeypatch.setattr(prd_svc, "_REPO_ROOT", tmp_path, raising=False)

    def _refuse_disk(rel: str) -> bool:
        raise AssertionError(f"placement read the disk for {rel}")

    monkeypatch.setattr(prd_svc, "_on_disk", _refuse_disk, raising=False)
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws headings.\n\n"
        "## Diagram blocks\n\n"
        "The shared Markdown component draws a mermaid fence. Add the mermaid "
        "library so the fence renders. Widgets are saved by "
        "`backend/app/services/widgets.py`.\n\n"
        "## Acceptance\n- a mermaid fence renders\n"
    )
    extra = [
        *_MANIFESTS,
        _MD_TEST,
        {"path": "backend/app/services/widgets.py", "kind": "file", "name": "widgets",
         "summary": "Saves a diagram widget."},
        {"path": "backend/tests/test_widgets_draw.py", "kind": "file",
         "name": "test_widgets_draw", "summary": "Tests the widget service."},
        {"path": "backend/tests/test_other.py", "kind": "file", "name": "test_other",
         "summary": "An unrelated test."},
    ]
    dry = _decompose_body(client, auth, monkeypatch, body, "No checkout", extra)
    diagram = _by_section(dry)["Diagram blocks"]
    touch = diagram["touchpoints"]
    assert "web/package.json" in touch, diagram["touchpoint_evidence"]
    assert "web/pnpm-lock.yaml" in touch, diagram["touchpoint_evidence"]
    assert "web/src/lib/markdown.test.tsx" in touch, diagram["touchpoint_evidence"]
    assert "backend/tests/test_widgets_draw.py" in touch, diagram["touchpoint_evidence"]
    assert "backend/tests/test_other.py" not in touch, touch
    assert _MD in touch


def test_a_request_does_not_invent_client_files_the_graph_lacks(
        client, auth, monkeypatch, tmp_path):
    """The router is the directory the graph has. api.ts is not invented.

    `_REPO_ROOT` is empty, so the server's own `web/src/lib/api.ts` cannot be
    the reason the path appears. The graph describes `get_prd` under
    `backend/app/routers` and no client module.
    """
    monkeypatch.setattr(prd_svc, "_REPO_ROOT", tmp_path, raising=False)
    citations = next(text for title, text in prd_svc.section_bodies(_P2_BODY).items()
                     if title == "Citations")
    body = (
        "# Diagrams\n\n"
        "## Problem\n\n"
        "The shared renderer (`web/src/lib/markdown.tsx`) draws headings.\n\n"
        f"## Citations\n\n{citations}\n\n"
        "## Acceptance\n"
        "- all of a document's citations resolve in one request\n"
    )
    dry = _decompose_body(client, auth, monkeypatch, body, "No client")
    proposal = _by_section(dry)["Citations"]
    routers = [t for t in proposal["touchpoints"] if t.startswith("backend/app/routers")]
    assert routers, proposal["touchpoint_evidence"]
    assert "web/src/lib/api.ts" not in proposal["touchpoints"], proposal["touchpoints"]
    assert "web/src/lib/queries.ts" not in proposal["touchpoints"], proposal["touchpoints"]


# ── GRPH-2751: a read symbol places the behavior, and shared files across sections order ──

_SPEND = "fleet/src/gbfleet/spend.py"
_CONFIG = "backend/app/config.py"
_ENTITLEMENTS = "backend/app/services/entitlements.py"
_WORK = "backend/app/work.py"
_OTHER = "backend/app/other.py"


def _p139_limits_graph():
    """Backend definitions of the limits P139 names, plus the fleet spend check."""
    return [
        {"path": _CONFIG, "kind": "file", "name": "config.py",
         "summary": "deployment settings including fleet_spend_cap"},
        {"path": f"{_CONFIG}::fleet_spend_cap", "kind": "symbol", "name": "fleet_spend_cap",
         "summary": "the deployment spend cap"},
        {"path": _ENTITLEMENTS, "kind": "file", "name": "entitlements.py",
         "summary": "org entitlements and org_spend_limit"},
        {"path": f"{_ENTITLEMENTS}::org_spend_limit", "kind": "symbol",
         "name": "org_spend_limit", "summary": "the org spend limit drains read"},
        {"path": "backend/tests/test_entitlements.py", "kind": "file",
         "name": "test_entitlements.py", "summary": "entitlements tests"},
        {"path": _SPEND, "kind": "file", "name": "spend.py",
         "summary": ("What a wave spent, and the budget that ends it. The watcher's "
                     "strict hold names every unreported attempt in the window.")},
        {"path": "fleet/src/gbfleet/cli.py", "kind": "file", "name": "cli.py",
         "summary": "the gbfleet command line"},
    ]


def test_a_fleet_section_that_reads_a_backend_config_field_gets_the_behavior_file(
        client, auth, monkeypatch):
    """P139 "Limits a watcher reads" names `fleet_spend_cap` and `org_spend_limit`.

    Those are values the watcher compares against. The work is the spend check
    in `fleet/src/gbfleet/spend.py`. Sabotage: skip `_place_behavior_of_reads`
    in `propose_touchpoints`.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Watcher spend\n\n"
        "## Limits a watcher reads\n\n"
        "Each cycle, the watcher reads the org limit for its project from the "
        "server, the same value drains read through `org_spend_limit`. It applies "
        "the lower of that and its own `--cap`, if given. If neither is stated, "
        "it starts work with no spend check. Spend in the window is still read "
        "from the attempt records, so status can report what was spent.\n\n"
        "The deployment's `fleet_spend_cap` binds both drains and watchers.\n\n"
        "## Acceptance\n- a watcher with no cap starts past any spend total\n"
    )
    prd = client.post("/api/prds", json={"title": "Watcher limits", "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], _p139_limits_graph())
    dry = decompose(client, auth, prd["id"])
    limits = _by_section(dry)["Limits a watcher reads"]
    assert _SPEND in limits["touchpoints"], limits["touchpoint_evidence"]
    assert any("reads or compares" in (e.get("evidence") or "")
               for e in limits["touchpoint_evidence"]), limits["touchpoint_evidence"]


def test_changing_the_config_field_still_places_its_file(client, auth, monkeypatch):
    """The control: "Change `fleet_spend_cap`" is work on the definition."""
    _quiet_search(monkeypatch)
    body = (
        "# Cap\n\n"
        "## The setting\n\n"
        "Change `fleet_spend_cap` so a deployment can state a default.\n\n"
        "## Acceptance\n- the setting is stored\n"
    )
    prd = client.post("/api/prds", json={"title": "Change the cap", "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], _p139_limits_graph())
    dry = decompose(client, auth, prd["id"])
    setting = _by_section(dry)["The setting"]
    paths = {t.split("::", 1)[0] for t in setting["touchpoints"]}
    assert _CONFIG in paths, setting["touchpoint_evidence"]


def test_sections_that_share_a_file_are_ordered(client, auth, monkeypatch):
    """Two sections editing one file, neither naming the other, are not parallel.

    Sabotage: drop the `propose_shared_file_links` call from `decompose`.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Shared file\n\n"
        "## First change\n\n"
        f"Edit `{_WORK}` to add the flag.\n\n"
        "## Second change\n\n"
        f"Edit `{_WORK}` to surface the flag.\n\n"
        "## Acceptance\n"
        "- First change: the flag is added\n"
        "- Second change: the flag is surfaced\n"
    )
    prd = client.post("/api/prds", json={"title": "Shared file", "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], [
        {"path": _WORK, "kind": "file", "name": "work.py", "summary": "the work flag"},
    ])
    dry = decompose(client, auth, prd["id"])
    by = _by_section(dry)
    assert _WORK in by["First change"]["touchpoints"], by["First change"]
    assert _WORK in by["Second change"]["touchpoints"], by["Second change"]
    deps = by["Second change"]["depends_on"]
    assert any(d["section"] == "First change" for d in deps), deps
    assert any("shares files with" in (d.get("why") or "") for d in deps), deps
    assert by["First change"]["depends_on"] == []


def test_sections_that_share_no_file_stay_unordered(client, auth, monkeypatch):
    """The control: different files, no heading mention, no shared-file edge."""
    _quiet_search(monkeypatch)
    body = (
        "# Separate files\n\n"
        "## First change\n\n"
        f"Edit `{_WORK}` to add the flag.\n\n"
        "## Second change\n\n"
        f"Edit `{_OTHER}` to record the result.\n\n"
        "## Acceptance\n"
        "- First change: the flag is added\n"
        "- Second change: the result is recorded\n"
    )
    prd = client.post("/api/prds", json={"title": "Separate files", "body": body},
                      headers=auth).json()
    _describe_prd(prd["id"], [
        {"path": _WORK, "kind": "file", "name": "work.py", "summary": "the work flag"},
        {"path": _OTHER, "kind": "file", "name": "other.py", "summary": "the result"},
    ])
    dry = decompose(client, auth, prd["id"])
    by = _by_section(dry)
    assert by["Second change"]["depends_on"] == [], by["Second change"]["depends_on"]
    assert by["First change"]["depends_on"] == []


# GRPH-2811. Cases from a dry run of GRPH-P142 on the box. The corpus copy is
# `fixtures/prds/GRPH-P142.md`; its rule findings are listed in the sidecar.
_TOGGLES = "backend/app/services/rule_toggles.py"
_PROPOSALS_TEST = "backend/tests/test_rule_proposals.py"


def _mention_graph(token: str):
    """A test whose entry names `token` and imports `rule_toggles.py`, as on the box."""
    nodes = [
        SimpleNamespace(path=_TOGGLES, kind="file", name="rule_toggles.py", summary=""),
        SimpleNamespace(path=_PROPOSALS_TEST, kind="file", name="test_rule_proposals.py",
                        summary=f"rule proposals; a proposal names {token} as its source"),
    ]
    edges = [SimpleNamespace(src=_PROPOSALS_TEST, dst=_TOGGLES, type="imports")]
    return nodes, edges


def test_a_short_token_in_another_files_entry_places_nothing():
    """P142's "Storage port" names `s3`. A test's graph entry names it too and depends on
    `rule_toggles.py`, which got four files twice and a false dependency.

    Sabotage: set `_SHORT_MENTION` to 0 and `rule_toggles.py` comes back (asserted below).
    """
    text = ("Storage port\nWhich adapter runs is one setting: `local` or `s3`, "
            "configured by endpoint and bucket.")
    nodes, edges = _mention_graph("s3")
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(nodes, text, edges)]
    assert _TOGGLES not in placed, placed


def test_the_short_token_guard_is_what_drops_the_mention(monkeypatch):
    """The sabotage, run: without the length floor the same graph places the file."""
    monkeypatch.setattr(prd_svc, "_SHORT_MENTION", 0)
    nodes, edges = _mention_graph("s3")
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(
        nodes, "Storage port\nOne setting: `s3`.", edges)]
    assert _TOGGLES in placed, placed


def test_a_longer_token_still_places_through_the_mention():
    """The control: a four-character name the same entry carries still reaches its definer."""
    nodes, edges = _mention_graph("qux9")
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(
        nodes, "Heading\nThe section changes `qux9`.", edges)]
    assert placed == [_TOGGLES], placed


_HOOK = ".grok/hooks/graphban-claim-manifest.json"
_P142_STORED_LAYOUT = (
    "Stored layout\n"
    "Under the project's root in the store:\n\n"
    "- `PRDs/<name>.md`, unchanged, two-way as today.\n"
    "- `preamble.md`, the governing preamble.\n"
    "- `references/<title>.md`, the newest version of each reference document.\n"
    "- `contracts/<link id>.md`, each contract this project owns.\n"
    "- `manifest.json`, one entry per document: id, kind, title, version, content hash "
    "and path.\n\n"
    "Everything but `PRDs/` is export-only.\n"
)


def test_a_file_the_section_lays_out_in_the_store_places_no_existing_file():
    """P142's "Stored layout" lists the `manifest.json` it writes. The one graph file whose
    entry names `manifest.json` (a `.grok` hook) is not that file."""
    nodes = [SimpleNamespace(path=_HOOK, kind="file", name="graphban-claim-manifest.json",
                             summary="the claim hook reads manifest.json")]
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(
        nodes, _P142_STORED_LAYOUT, [])]
    assert _HOOK not in placed, placed
    # The same name read, not made, still finds its one owner (GRPH-2513).
    read = [p for _o, p, _w, _c in prd_svc._resolve_named_things(
        nodes, "Heading\nThe hook reads `manifest.json` at start.", [])]
    assert read == [_HOOK], read


def test_which_data_file_mentions_make_the_file():
    makes = prd_svc._section_creates_data_file
    assert makes(_P142_STORED_LAYOUT, "manifest.json")
    assert makes("A sync run writes `preamble.md`, `references/x.md` and a "
                 "`manifest.json` whose entries carry the hash.", "manifest.json")
    # One bullet that opens with a file is not a layout; a read is not a make.
    assert not makes("- `supervisor.json`, the key store.\n", "supervisor.json")
    assert not makes("adding repository B stores nothing new in `supervisor.json`.",
                     "supervisor.json")
    assert not makes("It takes that project's key from `supervisor.json`.",
                     "supervisor.json")


def _route_graph(edges=True):
    files = ["backend/app/routers/specs.py", "backend/app/services/specs.py",
             "backend/app/services/design_sets.py", "backend/app/hashing.py",
             "backend/app/models/__init__.py", "backend/app/routers/projects.py",
             "backend/app/services/projects.py"]
    nodes = [SimpleNamespace(path=p, kind="file", name=p.rsplit("/", 1)[-1], summary="")
             for p in files]
    links = [SimpleNamespace(src="backend/app/routers/specs.py",
                             dst="backend/app/services/specs.py", type="imports"),
             SimpleNamespace(src="backend/app/routers/specs.py",
                             dst="backend/app/services/design_sets.py", type="imports")]
    return nodes, (links if edges else [])


def test_a_named_route_places_its_router_and_the_service_it_calls():
    """P142's "One library" opens with "`GET /specs/library` returns one more list"."""
    sentence = "One library\n`GET /specs/library` returns one more list, `documents_other`."
    for with_edges in (True, False):
        nodes, edges = _route_graph(with_edges)
        placed = [p for p, _why in prd_svc._served_route_files(nodes, edges, sentence)]
        assert placed == ["backend/app/routers/specs.py", "backend/app/services/specs.py"], (
            with_edges, placed)
    # A route no router serves yet places nothing.
    nodes, edges = _route_graph()
    assert prd_svc._served_route_files(
        nodes, edges, "`GET /project-links/{link_id}/contract` returns it") == []


def test_a_named_route_reaches_the_proposal(client, auth, monkeypatch):
    """Through `propose_touchpoints`: the router and service, not the router directory.

    Sabotage: drop the `_served_route_files` loop in `propose_touchpoints` and the
    section is left with `backend/app/routers/` or nothing.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Library\n\n## One library\n\n"
        "`GET /specs/library` returns one more list, `documents_other`, with a row for "
        "each reference document.\n\n"
        "## Acceptance\n- `GET /specs/library` returns `documents_other`\n"
    )
    prd = client.post("/api/prds", json={"title": "Library", "body": body},
                      headers=auth).json()
    nodes, _edges = _route_graph()
    _describe_prd(prd["id"], [{"path": n.path, "kind": "file", "name": n.name,
                               "summary": "module"} for n in nodes])
    dry = decompose(client, auth, prd["id"])
    tps = _by_section(dry)["One library"]["touchpoints"]
    assert "backend/app/routers/specs.py" in tps, tps
    assert "backend/app/services/specs.py" in tps, tps
    assert "backend/app/hashing.py" not in tps, tps


def test_the_shared_markdown_component_places_the_one_markdown_file():
    nodes = [SimpleNamespace(path=p, kind="file", name=p.rsplit("/", 1)[-1], summary="")
             for p in ("web/src/lib/markdown.tsx", "web/src/lib/markdown.test.tsx",
                       "web/src/lib/api.ts")]
    text = ("Citations in every body\nThe shared Markdown component reads citation "
            "tokens in prose.")
    assert [p for p, _w in prd_svc._named_component_files(nodes, text)] == [
        "web/src/lib/markdown.tsx"]
    # Two files of the stem leave it unsaid.
    nodes.append(SimpleNamespace(path="web/src/other/markdown.ts", kind="file",
                                 name="markdown.ts", summary=""))
    assert prd_svc._named_component_files(nodes, text) == []


def test_p142_corpus_dry_run(client, auth):
    """GRPH-P142's approved body against the repository's own graph.

    "Citations in every body" gets `web/src/lib/markdown.tsx`; "One library" gets the
    specs router and service; "Stored layout" gets no `.grok` hook; "Contracts for
    people" does not wait on "Citations in every body"; no section waits on another
    only for a bare directory.
    """
    import time
    from pathlib import Path

    from tests.test_decompose_corpus import _dry_run, read_corpus, seed_repo_graph

    path = Path(__file__).resolve().parent / "fixtures" / "prds" / "GRPH-P142.md"
    prd_id, version, body = read_corpus(path)
    assert (prd_id, version) == ("GRPH-P142", "v1.0")
    prd = client.post("/api/prds", json={"title": prd_id, "body": body},
                      headers=auth).json()
    seed_repo_graph(prd["project_id"])
    dry = _dry_run(client, auth, prd["id"], prd_id, time.perf_counter() + 300, ("", 0.0))
    by = _by_section(dry)

    assert "web/src/lib/markdown.tsx" in by["Citations in every body"]["touchpoints"]
    library = by["One library"]["touchpoints"]
    assert "backend/app/routers/specs.py" in library, library
    assert "backend/app/services/specs.py" in library, library
    for proposal in dry["proposals"]:
        pieces = [proposal, *(proposal.get("sub_items") or [])]
        for piece in pieces:
            assert _HOOK not in (piece.get("touchpoints") or []), proposal["section"]
            assert _TOGGLES not in (piece.get("touchpoints") or []), proposal["section"]
        for dep in proposal["depends_on"]:
            matched = dep.get("matched") or ""
            if "shares files with" in (dep.get("why") or ""):
                assert not all(m.strip().endswith("/") for m in matched.split(",")), dep
    contracts = [d["section"] for d in by["Contracts for people"]["depends_on"]]
    assert "Citations in every body" not in contracts, by["Contracts for people"]


# GRPH-3167. Cases from a dry run of GRPH-P152 on the box. The corpus copy is
# `fixtures/prds/GRPH-P152.md`. The box's graph carries `owns` edges the file-only corpus
# seed does not: `.cursor/hooks/gb_after_file_edit.py` defines `matches`, and
# `scan_topology.py` holds the field `ScanCell.categories`.
_EDIT_HOOK = ".cursor/hooks/gb_after_file_edit.py"
_SCANS = "backend/app/services/scans.py"
_TOPOLOGY = "backend/app/services/scan_topology.py"
_P152_DEFERRED = ("This PRD does not settle how a wrapped tool finds, parses or matches "
                  "files beyond what is written here.")
_CLI_SETUP = "cli/src/gban/setup.py"
#: The same phrase with the verb in its base form. `cli/src/gban/setup.py` defines `match`.
_BASE_FORM_VERBS = (
    "This does not settle how to find, parse or match files beyond this.",
    "A tool must find, parse or match files.",
    "Match files by glob.",
    "- Match files by glob.",
    "A scanner may parse or filter files.",
    "The script can normalize or merge records.",
    "It must check or build files.",
    "Then matching files are read, and merged records are kept.",
    # GRPH-P142: an adjective before a plural noun that is also in the verb list.
    "- A write whose body has no diagram returns both fields as empty lists.",
    "If neither holds, the caller already holds between files.",
)


def test_a_common_word_in_prose_is_not_the_function_of_that_name():
    """"finds, parses or matches files" is three verbs, not a function `matches` that files.

    The base form is the same verb: "find, parse or match files", "Match files by glob."

    Sabotage: drop the `_inflected_verb_and_object` check in `_prose_subsystem_names` and
    `matches` comes back, placing the hook. Drop the `_plain_english_verb` check and
    `match` comes back from every base-form sentence, placing `cli/src/gban/setup.py`.
    Drop the `_PLAIN_MODIFIERS` check and `empty` places the web file.
    """
    edges = [SimpleNamespace(src=_EDIT_HOOK, dst=f"{_EDIT_HOOK}::matches", type="owns"),
             SimpleNamespace(src=_CLI_SETUP, dst=f"{_CLI_SETUP}::match", type="owns"),
             SimpleNamespace(src="a/filters.py", dst="a/filters.py::filter", type="owns"),
             SimpleNamespace(src="a/merging.py", dst="a/merging.py::merge", type="owns"),
             SimpleNamespace(src="a/builder.py", dst="a/builder.py::build", type="owns"),
             SimpleNamespace(src="a/matcher.py", dst="a/matcher.py::matching", type="owns"),
             SimpleNamespace(src="a/merged.py", dst="a/merged.py::merged", type="owns"),
             SimpleNamespace(src="web/src/a/View.tsx", dst="web/src/a/View.tsx::empty",
                             type="owns"),
             SimpleNamespace(src="a/ranges.py", dst="a/ranges.py::between", type="owns")]
    assert prd_svc._prose_subsystem_names(_P152_DEFERRED) == []
    assert prd_svc._prose_subsystem_files(_P152_DEFERRED, edges) == []
    for text in _BASE_FORM_VERBS:
        assert prd_svc._prose_subsystem_names(text) == [], text
        assert prd_svc._prose_subsystem_files(text, edges) == [], text
    # The subject-verb reading GRPH-2756 relies on still holds, before a verb that is
    # also a plural noun ("lists") as well as before one that is not ("says").
    decompose = "backend/app/services/prds.py"
    edges.append(SimpleNamespace(src=decompose, dst=f"{decompose}::decompose", type="owns"))
    for text in ("When a symbol is missing, decompose says so.",
                 "decompose lists the symbols.", "- Decompose lists them."):
        assert [n.lower() for n in prd_svc._prose_subsystem_names(text)] == ["decompose"]
        assert [p for p, _why in prd_svc._prose_subsystem_files(text, edges)] == [decompose]
    # A name that is not an English word is still read where it opens its clause.
    assert prd_svc._prose_subsystem_names("run_drain files the item.") == ["run_drain"]


def test_a_plain_verb_is_recognised_in_its_regular_forms():
    verb = prd_svc._plain_english_verb
    for word in ("match", "Match", "matches", "matched", "matching", "merge", "merged",
                 "merging", "filter", "filters", "filtered", "build", "builds", "parse",
                 "parsing", "copies", "copied", "dropped", "skipping", "sort", "scan"):
        assert verb(word), word
    for word in ("decompose", "decomposes", "heartbeat", "sign_off", "run_drain", "status",
                 "process_all", "gitlab", "bless", "red"):
        assert not verb(word), word


_SWAMP = "cli/src/gban/swamp.py"


def _setup_edges():
    return [SimpleNamespace(src=_SWAMP, dst=f"{_SWAMP}::setup", type="owns"),
            SimpleNamespace(src=_CLI_SETUP, dst=f"{_CLI_SETUP}::match", type="owns")]


def test_a_prose_word_is_the_file_the_prd_writes_out_for_it():
    """GRPH-P114: "Setup writes no ..." is `gban setup`, whose file the PRD writes out.

    Sabotage: stop passing the PRD body to `_prose_subsystem_files` from
    `propose_touchpoints` (or drop the `written` lookup) and `swamp.py` comes back.
    """
    files = prd_svc._prose_subsystem_files
    text = "- D4. No secret-handling grant. Setup writes no `autoMode.allow` prose."
    body = f"## Scope\n\nIn: gban setup ({_CLI_SETUP}) for the grant.\n\n## D4\n\n{text}\n"
    # With no PRD to say otherwise, the one file with a function `setup` is placed.
    assert [p for p, _why in files(text, _setup_edges())] == [_SWAMP]
    placed = files(text, _setup_edges(), body)
    assert [p for p, _why in placed] == [_CLI_SETUP], placed
    assert "the PRD writes out" in placed[0][1] and _CLI_SETUP in placed[0][1], placed
    # Two files of that name, or a test of it, do not say which: nothing is placed.
    two = body + "The server side is backend/app/services/setup.py.\n"
    assert files(text, _setup_edges(), two) == []
    only_test = f"## Scope\n\nFiles: cli/tests/test_setup.py.\n\n{text}\n"
    assert [p for p, _why in files(text, _setup_edges(), only_test)] == [_SWAMP]
    # A file of that name the graph does not hold is not placed, and neither is `swamp.py`.
    absent = f"## Scope\n\nIn: gban setup (tools/setup.py).\n\n{text}\n"
    assert files(text, _setup_edges(), absent) == []
    # The PRD writes out the file that defines the function: nothing changes.
    same = f"## Scope\n\nThe wizard is {_SWAMP}; see docs/setup.md.\n\n{text}\n"
    assert [p for p, _why in files(text, _setup_edges(), same)] == [_SWAMP]


def test_the_prd_written_file_reaches_a_dry_run(client, auth):
    """End to end: the section about `gban setup` gets `setup.py`, not `swamp.py`."""
    body = ("## Problem\n\ngban setup grants nothing today.\n\n"
            "## Grant\n\n- Setup writes no `autoMode.allow` prose.\n"
            "- Setup records the grant it made.\n\n"
            f"## Scope\n\nIn: gban setup ({_CLI_SETUP}) for the grant.\n")
    prd = client.post("/api/prds", json={"title": "Setup grant", "body": body},
                      headers=auth).json()
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        code_graph.describe_code(
            db, project_id=prd["project_id"],
            nodes=[{"path": p, "kind": "file", "summary": ""} for p in (_SWAMP, _CLI_SETUP)],
            edges=[{"src": _SWAMP, "dst": f"{_SWAMP}::setup", "type": "owns"},
                   {"src": _CLI_SETUP, "dst": f"{_CLI_SETUP}::match", "type": "owns"}])
    finally:
        db.close()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert _CLI_SETUP in by["Grant"]["touchpoints"], by["Grant"]
    assert _SWAMP not in by["Grant"]["touchpoints"], by["Grant"]["touchpoint_evidence"]


def test_the_same_word_written_as_code_is_matched():
    """The text marks it as code: a call places the one file that defines it."""
    nodes = [SimpleNamespace(path=_EDIT_HOOK, kind="file", name="gb_after_file_edit.py",
                             summary="")]
    edges = [SimpleNamespace(src=_EDIT_HOOK, dst=f"{_EDIT_HOOK}::matches", type="owns")]
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(
        nodes, "Edit hook\nThe hook's `matches()` treats a glob as a prefix.", edges)]
    assert placed == [_EDIT_HOOK], placed


def _categories_graph():
    nodes = [SimpleNamespace(path=p, kind="file", name=p.rsplit("/", 1)[-1],
                             summary="Categories this box carries (subset of "
                                     "scans.CATEGORIES)." if p == _TOPOLOGY else "")
             for p in (_SCANS, _TOPOLOGY)]
    edges = [SimpleNamespace(src=_TOPOLOGY, dst=f"{_TOPOLOGY}::ScanCell.categories",
                             type="owns"),
             SimpleNamespace(src=_SCANS, dst=f"{_SCANS}::scans_due", type="owns")]
    return nodes, edges


def test_a_lowercase_field_is_not_the_constant_the_section_names():
    """`ScanCell.categories` is a field whose comment mentions `scans.CATEGORIES`.

    Sabotage: return `members.get(low, [])` unfiltered from `member_files` and
    `scan_topology.py` is credited with `CATEGORIES` again.
    """
    nodes, edges = _categories_graph()
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(
        nodes, "S1\nAdd the four categories to `CATEGORIES`.", edges)]
    assert _TOPOLOGY not in placed, placed
    # A field written the way the graph spells it still places its file.
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(
        nodes, "S1\nAdd `ScanCell.categories` to the cell.", edges)]
    assert placed == [_TOPOLOGY], placed


def test_the_file_the_prd_names_beside_a_name_holds_it():
    """P152's Problem writes "(`backend/app/services/scans.py`, `CATEGORIES`)".

    Sabotage: drop the `_PATH_NAME_PAIR` loop in `module_qualifiers` and S1's
    `CATEGORIES` places nothing.
    """
    prd_body = ("## Problem\nThe categories are fixed (`backend/app/services/scans.py`, "
                "`CATEGORIES`).\n")
    qualifiers = prd_svc.module_qualifiers(prd_body)
    assert qualifiers["categories"] == _SCANS, qualifiers
    nodes, edges = _categories_graph()
    out = prd_svc._resolve_named_things(
        nodes, "S1\nAdd the four categories to `CATEGORIES`.", edges, qualifiers=qualifiers)
    assert [(p, w) for _o, p, w, _c in out] == [
        (_SCANS, f"the section names `CATEGORIES`, and the PRD names this file for it "
                 f"(`{_SCANS}`, `CATEGORIES`)")], out
    # A plain word is not paired: "(`cli.py`, `run`)" says nothing about every `run`.
    assert "run" not in prd_svc.module_qualifiers("(`backend/app/cli.py`, `run`)")


def _seed_p152_box_edges(project_id: str) -> None:
    from app.db import SessionLocal
    from app.models import CodeEdge, utcnow
    from tests.test_decompose_corpus import seed_owns_edges

    seed_owns_edges(project_id)
    now = utcnow()
    db = SessionLocal()
    try:
        for src, dst in ((_EDIT_HOOK, f"{_EDIT_HOOK}::matches"),
                         (_TOPOLOGY, f"{_TOPOLOGY}::ScanCell.categories")):
            db.add(CodeEdge(project_id=project_id, src=src, dst=dst, type="owns",
                            created_at=now))
        db.commit()
    finally:
        db.close()


def test_p152_corpus_dry_run(client, auth):
    """GRPH-P152's approved body against the repository's graph and the box's edges.

    No section gets the `.cursor` edit hook; S1 gets `scans.py` because the Problem names
    it for `CATEGORIES`, and not `scan_topology.py`.
    """
    import time
    from pathlib import Path

    from tests.test_decompose_corpus import _dry_run, read_corpus, seed_repo_graph

    path = Path(__file__).resolve().parent / "fixtures" / "prds" / "GRPH-P152.md"
    prd_id, version, body = read_corpus(path)
    assert (prd_id, version) == ("GRPH-P152", "v1.0")
    prd = client.post("/api/prds", json={"title": prd_id, "body": body},
                      headers=auth).json()
    seed_repo_graph(prd["project_id"])
    _seed_p152_box_edges(prd["project_id"])
    dry = _dry_run(client, auth, prd["id"], prd_id, time.perf_counter() + 300, ("", 0.0))
    by = _by_section(dry)

    for proposal in dry["proposals"]:
        for piece in [proposal, *(proposal.get("sub_items") or [])]:
            assert _EDIT_HOOK not in (piece.get("touchpoints") or []), proposal["section"]
    s1 = by["S1. Categories and the scan record"]
    assert _SCANS in s1["touchpoints"], s1["touchpoint_evidence"]
    assert _TOPOLOGY not in s1["touchpoints"], s1["touchpoint_evidence"]
    why = {e["path"]: e["evidence"] for e in s1["touchpoint_evidence"]}
    assert "the PRD names this file for it" in why[_SCANS], why
    assert "`CATEGORIES`" in why[_SCANS], why


# GRPH-3169. P152's "Categories and the controls they evidence" backticks the scan
# categories `secrets` and, in its closing note, `security`. `security` is a segment of
# `backend/app/security/secrets.py`, and it was read as the section naming that file's home.
_SECRETS = "backend/app/security/secrets.py"
_P152_CATEGORIES = "Categories and the controls they evidence"


def _secrets_placed(text: str) -> list[str]:
    nodes = [SimpleNamespace(path=_SECRETS, kind="file", name="secrets.py", summary="")]
    return [p for _o, p, _w, _c in prd_svc._resolve_named_things(nodes, text)]


def test_a_home_directory_is_a_place_the_section_names_not_another_backticked_value():
    """Both readings of `security` beside the plain word `secrets`.

    Sabotage: match the home against the section's text as written, backticked values
    included, and every "value" line below places `security/secrets.py`.
    """
    for value in (
        "Each `secrets` record carries counts. Partly covered by `security` already.",
        "`category` = `secrets` or `security`.",
        "| `secrets` | CC6.1 |\n| `security` | CC7.1 |\n\nA `secrets` result is per commit.",
        "Findings in `security` and `secrets` stay on the box.",
    ):
        assert _secrets_placed(value) == [], value
    for place in (
        "Change `secrets` in the security package.",
        "Change `secrets` under `backend/app/security/`.",
        "Change `secrets` in `app/security`.",
        "Change `secrets` in the `security` package.",
        "The `security` directory holds `secrets`.",
        "Change `secrets` under `security`.",
        "Change `secrets` inside the `security` tree.",
    ):
        assert _secrets_placed(place) == [_SECRETS], place


def test_p152_categories_section_is_not_given_the_credential_module(client, auth):
    """GRPH-P152's approved body: the category `secrets` is not `security/secrets.py`.

    The table alone is GRPH-3160's rule (a word only table rows list). A sentence about
    the category takes the word out of the table, and `security` in the section's closing
    note is still another category, not the file's home.
    """
    from app.db import SessionLocal
    from tests.test_decompose_corpus import CORPUS, read_corpus, seed_repo_graph

    _id, _version, body = read_corpus(CORPUS / "GRPH-P152.md")
    section = prd_svc.section_bodies(body)[_P152_CATEGORIES]
    assert "`secrets`" in section and "`security`" in section
    prd = client.post("/api/prds", json={"title": "Scanners", "body": body},
                      headers=auth).json()
    seed_repo_graph(prd["project_id"])
    db = SessionLocal()
    try:
        row = prd_svc.get_prd(db, prd["id"])
        as_written = prd_svc.propose_touchpoints(db, row, _P152_CATEGORIES, section)
        in_prose = prd_svc.propose_touchpoints(
            db, row, _P152_CATEGORIES,
            f"{section}\n\nA `secrets` record carries the counts of what it found.")
        placed = prd_svc.propose_touchpoints(
            db, row, _P152_CATEGORIES,
            f"{section}\n\nChange `secrets` in the security package to read the token.")
    finally:
        db.close()
    assert _SECRETS not in [e["path"] for e in as_written], as_written
    assert _SECRETS not in [e["path"] for e in in_prose], in_prose
    assert _SECRETS in [e["path"] for e in placed], placed


def test_p152_has_no_rule_5_exception_for_the_categories_section():
    """The corpus rules hold for P152 with no exception listed (GRPH-3169)."""
    import json

    from tests.test_decompose_corpus import CORPUS

    listed = json.loads((CORPUS / "GRPH-P152.exceptions.json").read_text())["exceptions"]
    assert listed == [], listed


# GRPH-3183. Cases from a dry run of GRPH-P155 on the box. The corpus copy is
# `fixtures/prds/GRPH-P155.md`. The box's graph carries class members, so `head_sha` in S1
# reached `PullRequest.head_sha` in the CLI's branch cleaner.
_CLEAN_BRANCHES = "cli/src/gban/clean_branches.py"
_CANVAS_EDGES = "web/src/features/code/canvas/edges.ts"
_STACK_PUBLISH = "backend/app/services/stack_publish.py"
_P155_S1 = "S1. Build the report"
_P155_S2 = "S2. Send it on the normal sync"


def test_p155_corpus_dry_run(client, auth):
    """GRPH-P155's approved body against the repository's graph and the box's edges.

    Sabotage: drop the `_is_the_reader` check in `_mention_role` and S2 loses
    `box_push.py`. Drop it and `_PATH_SENTENCE_BREAK` both, and S2 loses the model, the
    migrations directory and the settings panel too. Drop the
    `_only_a_record_key` check in `_resolve_named_things` and S1 gets both wrong files.
    Drop the `propose_colocated_links` call in `decompose` and S2 depends on nothing.
    """
    import re
    import time

    from app.db import SessionLocal
    from app.models import CodeEdge, CodeNode, utcnow
    from tests.test_decompose_corpus import (
        CORPUS, _dry_run, read_corpus, seed_owns_edges, seed_repo_graph)

    prd_id, version, body = read_corpus(CORPUS / "GRPH-P155.md")
    assert (prd_id, version) == ("GRPH-P155", "v1.0")
    prd = client.post("/api/prds", json={"title": prd_id, "body": body},
                      headers=auth).json()
    seed_repo_graph(prd["project_id"])
    seed_owns_edges(prd["project_id"])
    db = SessionLocal()
    try:
        # The dry run was made before S1 was built. The seed reads the live checkout, where
        # the builder now exists, so it is taken out: S1 creates it in this case.
        built = (_STACK_PUBLISH, "backend/tests/test_stack_publish.py")
        db.query(CodeNode).filter(CodeNode.project_id == prd["project_id"],
                                  CodeNode.path.in_(built)).delete()
        db.query(CodeEdge).filter(CodeEdge.project_id == prd["project_id"],
                                  CodeEdge.src.in_(built)).delete()
        db.add(CodeEdge(project_id=prd["project_id"], src=_CLEAN_BRANCHES,
                        dst=f"{_CLEAN_BRANCHES}::PullRequest.head_sha", type="owns",
                        created_at=utcnow()))
        db.commit()
    finally:
        db.close()
    dry = _dry_run(client, auth, prd["id"], prd_id, time.perf_counter() + 300, ("", 0.0))
    by = _by_section(dry)
    s1, s2 = by[_P155_S1], by[_P155_S2]

    named = [p for p in re.findall(r"`([^`\s]+)`", prd_svc.section_bodies(body)[_P155_S2])
             if "/" in p and not p.startswith("/")]
    assert len(named) == 7 and "backend/alembic/versions/" in named, named
    files = {t.split("::", 1)[0] for t in s2["touchpoints"]}
    assert not set(named) - files, (sorted(set(named) - files), s2["touchpoint_evidence"])

    assert _CLEAN_BRANCHES not in s1["touchpoints"], s1["touchpoint_evidence"]
    assert _CANVAS_EDGES not in s1["touchpoints"], s1["touchpoint_evidence"]

    links = {d["section"]: d for d in s2["depends_on"]}
    assert set(links) == {_P155_S1} and s1["depends_on"] == [], (s1, s2)
    assert links[_P155_S1]["reference"] == "same_file", links
    # The section that makes the builder creates the file; the other one waits for it.
    creates = {name: {e["path"]: e["create"] for e in p["touchpoint_evidence"]}
               for name, p in (("s1", s1), ("s2", s2))}
    assert creates["s1"][_STACK_PUBLISH] is True, creates
    assert creates["s2"][_STACK_PUBLISH] is False, creates


def test_a_read_verb_covers_only_its_own_sentence():
    """A path written out in full takes its role from its own sentence.

    Sabotage: drop `_PATH_SENTENCE_BREAK` from the breaks in `_mention_role`.
    """
    def read(text: str, path: str = "a/b.py") -> bool:
        return prd_svc._is_read_only_path(text, path, outright=True)

    for text in (
        "The job reads the config. It is a new column in `a/b.py`.",
        "The job reads the config. `a/b.py` shows the switch.",
        "- The job reads the config.\n- The switch shows in `a/b.py`.",
        "The switch is read through `enabled` in `a/b.py`.",
    ):
        assert not read(text), text
    for text in (
        "The job reads `x/y.py` and `a/b.py`.",
        "The job reads the rows, e.g. `a/b.py`.",
        "The job reads these files.\n- `x/y.py`\n- `a/b.py`",
        "Rules are read by the loader from `a/b.py`.",
        "Two files are read by the loader: `x/y.py`, `a/b.py`.",
        "It is read through `a/b.py`, unchanged.",
        # GRPH-P143: an example of the kind of file, not a file the section changes.
        "Generated files (for example `a/b.py`, docs indexes) stay held.",
    ):
        assert read(text), text


def test_a_record_key_is_told_from_a_name_the_section_changes():
    """Every mention has to be a key; one mention elsewhere keeps the name."""
    key = prd_svc._only_a_record_key
    listed = "Each has `id`, `path` (the component's directory), `head_sha` and `categories`."
    assert key(listed, "head_sha") and key(listed, "categories")
    assert key("`hosts`, `edges` and `empties` are empty arrays.", "edges")
    assert not key(f"{listed} Change `head_sha` in the cleaner.", "head_sha")
    assert not key("Change `alerts`, `waits` and `links` in the services.", "alerts")
    assert not key("Rename `head_sha`.", "head_sha")
    assert not key("", "head_sha")


def test_a_section_beside_what_another_makes_depends_on_it():
    order = ["S1. Build the report", "S2. Send it", "S3. Build the page"]
    text = "The sender lives beside the {} in a new `a/pub.py`."

    def links(noun: str, sections=order[:2], **kw):
        evidence = {s: [] for s in sections}
        evidence["S2. Send it"].append(
            {"path": "a/pub.py", "evidence": "named; the section creates it", "create": True})
        edges = prd_svc.propose_colocated_links(
            sections, {"S2. Send it": text.format(noun)}, evidence, set(sections), [], **kw)
        return [(e["section"], e["depends_on"]) for e in edges], evidence

    edges, evidence = links("builder")
    assert edges == [("S2. Send it", "S1. Build the report")]
    assert [e["path"] for e in evidence["S1. Build the report"]] == ["a/pub.py"]
    assert evidence["S2. Send it"][0]["created_by"] == "S1. Build the report"
    # Nobody makes a reader, two sections make a builder, and its own noun is itself.
    assert links("reader")[0] == links("sender")[0] == links("builder", order)[0] == []
    # A section with no acceptance never signs off, so nothing waits on it.
    assert links("builder", no_acceptance={"S1. Build the report"})[0] == []
    # "The builder" with no place is as likely a person.
    said = {"S2. Send it": "Tell the builder in the reply. See `a/pub.py`."}
    assert prd_svc.propose_colocated_links(order[:2], said, {}, set(order), []) == []


# GRPH-3189. A `touchpoints` or `splits` key that matches nothing used to be dropped
# without a word: P152's four piece lists keyed by heading alone were all lost, and the
# items went out with the bare touchpoint `scripts`.

def test_touchpoint_keys_resolve_to_a_section_a_piece_or_are_named():
    sections = ["1. Secrets", "2. Scans"]
    pieces = {"1. Secrets": ["Part 1: rotate", "Shared"], "2. Scans": ["Shared"]}
    out, ignored = prd_svc.resolve_touchpoint_keys({
        "secrets": ["a.py"],
        "Secrets - Shared": ["b.py"],
        "part 1: rotate": ["c.py"],
        "Shared": ["d.py"],
        "Nowhere": ["e.py"],
    }, sections, pieces)
    assert out == {"1. Secrets": ["a.py"], "1. Secrets — Shared": ["b.py"],
                   "1. Secrets — Part 1: rotate": ["c.py"]}
    assert [e["key"] for e in ignored] == ["Shared", "Nowhere"]
    assert "1. Secrets, 2. Scans" in ignored[0]["reason"]
    assert ignored[1]["reason"] == "names no proposed section and no offered piece"
    assert all(e["accepted"] == prd_svc.TOUCHPOINT_KEY_FORMS for e in ignored)


def _p99_call(client, auth, *, create=False, **kwargs):
    from app.db import SessionLocal
    from tests.prd_approve import approve_id
    from tests.test_decompose_prd import _p99_prd

    prd = _p99_prd(client, auth)
    if create:
        approve_id(prd["id"])
    db = SessionLocal()
    try:
        return prd, prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]),
                                      create=create, **kwargs)
    finally:
        db.close()


def test_a_bare_piece_heading_keys_that_piece_and_an_unmatched_key_is_named(client, auth):
    from tests.test_decompose_prd import _P99_GIVEN, _P99_S3_HEADING

    own = ["web/src/features/alerts/DrainAlert.tsx"]
    _prd, out = _p99_call(client, auth, touchpoints={
        _P99_S3_HEADING: _P99_GIVEN, "Bell": own, "part 9: nothing": ["x.py"]})
    s3 = next(p for p in out["proposals"] if p["section"] == _P99_S3_HEADING)
    by = {s["heading"]: s for s in s3["sub_items"]}
    assert by["Bell"]["touchpoints"] == own
    assert [e["key"] for e in out["touchpoints_ignored"]] == ["part 9: nothing"]
    assert out["splits_ignored"] == []


def test_create_files_nothing_when_a_touchpoints_key_matches_nothing(client, auth):
    from app.db import SessionLocal
    from app.models import Item
    from tests.test_decompose_prd import _P99_S3_HEADING

    with pytest.raises(prd_svc.DecomposeKeysUnmatched) as e:
        prd, _out = _p99_call(client, auth, create=True,
                              splits={_P99_S3_HEADING: ["Server", "Bell"]},
                              touchpoints={"part 9: nothing": ["x.py"]})
    assert "'part 9: nothing'" in str(e.value)
    assert "<section> — <piece heading>" in str(e.value)
    db = SessionLocal()
    try:
        titles = [r.title for r in db.query(Item).all()]
    finally:
        db.close()
    assert not [t for t in titles if _P99_S3_HEADING in t]


def test_an_unmatched_splits_heading_is_named_and_refused(client, auth):
    from tests.test_decompose_prd import _P99_GIVEN, _P99_S3_HEADING

    given = {_P99_S3_HEADING: _P99_GIVEN}
    _prd, dry = _p99_call(client, auth, touchpoints=given,
                          splits={_P99_S3_HEADING: ["Server", "Gong"],
                                  "No such section": ["Server"]})
    assert [(e["section"], e.get("heading")) for e in dry["splits_ignored"]] == [
        (_P99_S3_HEADING, "Gong"), ("No such section", None)]
    with pytest.raises(prd_svc.DecomposeKeysUnmatched) as e:
        _p99_call(client, auth, create=True, touchpoints=given,
                  splits={_P99_S3_HEADING: ["Gong"]})
    assert "'Gong'" in str(e.value)


def test_the_tool_description_states_the_piece_key_form():
    from app.mcp_server import TOOLS

    tool = next(t for t in TOOLS if t["name"] == "decompose_prd")
    assert '"<section> - <piece heading>"' in tool["description"]


def test_a_table_model_is_placed_in_the_file_that_defines_it():
    """GRPH-3597: the model file's entry names neither the table nor the class.

    The `owns` edge `knowledge.py -> knowledge.py::Knowledge` is what places it.
    Sabotage: drop the owns lookup in `_table_model_file` and this falls back to
    `models/__init__.py`.
    """
    from app.services import prds as prd_svc
    described = [("backend/app/models/__init__.py", "the models package."),
                 ("backend/app/models/knowledge.py", "a sibling model module.")]
    edges = [SimpleNamespace(src="backend/app/models/knowledge.py",
                             dst="backend/app/models/knowledge.py::Knowledge",
                             type="owns")]
    assert prd_svc._table_model_file(described, "knowledges", edges) == (
        "backend/app/models/knowledge.py")
    # Case on the owns name does not matter.
    lower = [SimpleNamespace(src="backend/app/models/knowledge.py",
                             dst="backend/app/models/knowledge.py::knowledge",
                             type="owns")]
    assert prd_svc._table_model_file(described, "knowledges", lower) == (
        "backend/app/models/knowledge.py")
    # Without the edge the graph cannot say, so the package module is the fallback.
    assert prd_svc._table_model_file(described, "knowledges") == (
        "backend/app/models/__init__.py")


def test_a_prd_field_places_the_model_file_whose_owns_edge_defines_the_class():
    """GRPH-3597 caller: `_resolve_named_things` must pass edges into `_table_model_file`.

    The knowledge file's entry names neither `knowledges` nor `Knowledge`. The
    migration names `knowledges.stored_body`. Sabotage: stop passing `edges` at the
    call, or drop the owns lookup, and the field lands on `models/__init__.py`.
    """
    nodes = [
        SimpleNamespace(path="backend/app/models/__init__.py", kind="file", name="",
                        summary="SQLAlchemy models."),
        SimpleNamespace(path="backend/app/models/knowledge.py", kind="file", name="",
                        summary="A sibling model module."),
        SimpleNamespace(path="backend/alembic/versions/0999_knowledge_body.py",
                        kind="file", name="",
                        summary="`knowledges.stored_body` — the stored text."),
    ]
    edges = [SimpleNamespace(src="backend/app/models/knowledge.py",
                             dst="backend/app/models/knowledge.py::Knowledge",
                             type="owns")]
    out = prd_svc._resolve_named_things(
        nodes, "Heading\nSetup reads `stored_body`.", edges=edges)
    placed = [p for _o, p, _w, _c in out]
    assert "backend/app/models/knowledge.py" in placed, out
    assert "backend/app/models/__init__.py" not in placed, out
