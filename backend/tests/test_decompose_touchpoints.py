"""decompose_prd never proposes a touchpoint the repository no longer has (GRPH-2012).

Seen on GRPH-P105 S1: the section named `web/src/features/settings/CredentialsPanel.tsx`
and the proposal came back with `web/src/features/provider/ProviderView.tsx`, a path
origin/main does not have. The server holds no checkout; a node `describe_code` marked
stale (`fresh=False`) is the graph saying the file is gone, and decompose must read it.
"""
from types import SimpleNamespace

from app.services import prds as prd_svc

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

    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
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

    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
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

    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    proposals = dry["proposals"]
    for p in proposals:
        assert "fleet/src/gbfleet/bench.py" not in p["touchpoints"], p["touchpoints"]
        assert not any(e.get("create") for e in p["touchpoint_evidence"]), p

    # No section waits on another through a create nobody proposed: before GRPH-2247,
    # "Partial baselines" and "Quick sample" each depended on "Drain" for `bench.py`.
    assert {p["section"]: p["depends_on"] for p in proposals} == {
        "Drain: one task per idle tick": [], "Partial baselines": [], "Quick sample": []}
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

    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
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
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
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
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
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
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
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
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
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
