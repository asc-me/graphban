"""decompose_prd proposes the repository paths a section names outright (GRPH-2024).

Seen on GRPH-P105 S1, 2026-11-28: the section backticks nine paths that all exist, and
`decompose_prd(create=false)` proposed five — three of the nine, plus
`backend/app/routers/memory.py` (a bare-name match on `memory.py`, which the section had
written as `backend/app/services/memory.py`) and `backend/app/services/delegation.py` (from
`delegation.tier`, a decider role name). The web and docs paths dropped out, so the section
read as one area and was not split.

The graph here is the shape that produces it: a describe pass pruned to one subtree, which
stales every node outside it, and files the graph never described.
"""
from types import SimpleNamespace

from app.services import prds as prd_svc
from tests.decompose_call import decompose

_S1 = "7. S1 — Per-job decider resolution"
_S1_BODY = """\
Two pieces. The provider page depends on the resolution and store.

**Resolution and store.** `platform.resolve_decider` (`backend/app/services/platform.py`, \
routes in `backend/app/routers/platform.py`) takes a role: `memory.decide`, \
`grill.classify` or `delegation.tier`. Each role resolves project → org → platform like \
chat roles; a role with no pointer has no decider. Memory's existing pointer becomes the \
`memory.decide` role with no behaviour change (`backend/app/services/memory.py`). The \
stored-answer record of D5 (job, head, state hash, answer, abstention, calibration it was \
read under) is shared by every job, with its model in `backend/app/models/__init__.py` and \
a migration in `backend/alembic/versions/`. Each role's pointer stores its calibrated \
thresholds and abstain band (D4). The role pointer routes are documented in \
`docs/api-reference.md`.

Acceptance:

- `backend/tests/test_decider_resolution.py`: each of the three roles resolves \
independently at project, org and platform level; a role with no pointer resolves to none.

**Provider page.** The Settings → AI providers page \
(`web/src/features/settings/CredentialsPanel.tsx`) shows a decider pointer per role, with \
the head and whether its gate has passed.

Acceptance:

- `web/src/features/settings/CredentialsPanel.test.tsx`: the page lists a pointer per role \
with its head and gate state.
"""

_NAMED = [
    "backend/app/services/platform.py",
    "backend/app/routers/platform.py",
    "backend/app/services/memory.py",
    "backend/app/models/__init__.py",
    "backend/alembic/versions/",
    "docs/api-reference.md",
    "web/src/features/settings/CredentialsPanel.tsx",
    "web/src/features/settings/CredentialsPanel.test.tsx",
    "backend/tests/test_decider_resolution.py",
]


def _node(path, kind="file", name="", summary=""):
    return {"path": path, "kind": kind, "name": name, "summary": summary or path}


def _p105_s1(client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = f"# Deciders\n\n## {_S1}\n\n{_S1_BODY}\n## Acceptance\n- each role resolves\n"
    prd = client.post("/api/prds", json={"title": "Deciders", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            _node("backend/app/services/platform.py"),
            _node("backend/app/services/memory.py", summary="memory shards and adjudication"),
            _node("backend/app/models/__init__.py", summary="ORM models"),
            _node("web/src/features/settings/CredentialsPanel.tsx", summary="AI providers"),
            _node("backend/app/routers/platform.py"),
            _node("backend/app/routers/memory.py", summary="memory routes"),
            _node("backend/app/services/delegation.py", summary="delegation tier suggestion"),
            _node("backend/app/services/delegation.py::tier_for", "symbol", "tier_for",
                  "the tier a delegation asks for"),
            _node("backend/alembic/versions/0001_init.py", summary="initial schema"),
        ])
        # A describe pass over one subtree with prune: every node outside it goes stale,
        # though the files are all still in the repository.
        code_graph.describe_code(db, project_id=pid, prune=True, nodes=[
            _node("backend/app/routers/platform.py"),
            _node("backend/app/routers/memory.py", summary="memory routes"),
            _node("backend/app/services/delegation.py", summary="delegation tier suggestion"),
            _node("backend/app/services/delegation.py::tier_for", "symbol", "tier_for",
                  "the tier a delegation asks for"),
            _node("backend/alembic/versions/0001_init.py", summary="initial schema"),
        ])
    finally:
        db.close()
    dry = decompose(client, auth, prd["id"])
    return {p["section"]: p for p in dry["proposals"]}[_S1]


def test_every_path_the_section_names_outright_is_proposed(client, auth, monkeypatch):
    s1 = _p105_s1(client, auth, monkeypatch)
    paths = {e["path"] for e in s1["touchpoint_evidence"]}
    for path in _NAMED:
        assert path in paths, (path, s1["touchpoint_evidence"])
    # The web and docs trees are back, so the section is more than one area.
    assert {prd_svc.touchpoint_area(p) for p in paths} >= {"backend", "web", "docs"}


def test_a_full_path_is_not_a_bare_name_match_elsewhere(client, auth, monkeypatch):
    """`backend/app/services/memory.py` (stale) is proposed; `routers/memory.py` (live) is not.

    Sabotage: running the bare-name tier on the whole text again, so `memory.py` inside the
    full path matches the router, fails here.
    """
    s1 = _p105_s1(client, auth, monkeypatch)
    paths = {e["path"] for e in s1["touchpoint_evidence"]}
    assert "backend/app/services/memory.py" in paths
    assert "backend/app/routers/memory.py" not in paths, s1["touchpoint_evidence"]
    by = {e["path"]: e["evidence"] for e in s1["touchpoint_evidence"]}
    assert by["backend/app/services/memory.py"].startswith(
        "path `backend/app/services/memory.py` named in the section")


def test_a_role_string_does_not_place_its_module(client, auth, monkeypatch):
    """`delegation.tier` is a role name; delegation.py defines `tier_for`, not `tier`."""
    s1 = _p105_s1(client, auth, monkeypatch)
    paths = {e["path"] for e in s1["touchpoint_evidence"]}
    assert "backend/app/services/delegation.py" not in paths, s1["touchpoint_evidence"]


def _ns(path, kind="file", name="", summary=""):
    return SimpleNamespace(path=path, kind=kind, name=name, summary=summary)


def test_a_plain_member_places_its_module_only_when_the_graph_holds_it():
    nodes = [_ns("backend/app/services/delegation.py"),
             _ns("backend/app/services/links.py")]
    assert prd_svc._resolve_named_things(nodes, "A role: `delegation.tier`.") == []
    # A member that is not a plain word is still a name in the module (GRPH-1980).
    out = prd_svc._resolve_named_things(nodes, "Today `links.link_endpoints` reads both.")
    assert [p for _o, p, _e, _c in out] == ["backend/app/services/links.py"]
    # The graph holding the symbol in that module is what lets a plain word place it.
    nodes.append(_ns("backend/app/services/delegation.py::tier", "symbol", "tier"))
    out = prd_svc._resolve_named_things(nodes, "A role: `delegation.tier`.")
    assert [p for _o, p, _e, _c in out] == ["backend/app/services/delegation.py"]


def test_named_repo_paths_reads_only_rooted_paths():
    roots, inner = {"backend", "web"}, {"app", "services", "src"}
    text = ("`backend/app/x.py`, `backend/alembic/versions/`, `services/links.link_endpoints`, "
            "`/v1/systemone`, `backend/app/services/*`, `web/src/A.test.tsx`, "
            "`backend/app/x.py`, `services/waits.py`, `docs/api-reference.md`"
            "\n```\n`docs/fenced.md`\n```\n")
    # `services/waits.py` is relative: the graph knows `services` only below a root. `docs`
    # is a tree the graph never described, so its path is still read from the root.
    assert prd_svc._named_repo_paths(text, roots, inner) == [
        "backend/app/x.py", "backend/alembic/versions/", "web/src/A.test.tsx",
        "docs/api-reference.md"]
    # Where something used to live is not a write target (GRPH-2012).
    assert prd_svc._names_as_former("it used to live in `web/a.tsx`.", "web/a.tsx")
    assert not prd_svc._names_as_former("Update `web/a.tsx`.", "web/a.tsx")


def test_one_named_full_path_beats_a_live_file_of_the_same_name(client, auth, monkeypatch):
    """The acceptance case on its own, with room under `_TP_MAX` for a wrong match to show.

    The section names `backend/app/services/memory.py`, whose node is stale; the graph's
    only live `memory.py` is the router. The service is proposed and the router is not.
    Sabotage: matching bare file names against the whole text again proposes the router.
    """
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = ("# Memory\n\n## Pointer\nThe pointer moves into "
            "`backend/app/services/memory.py` with no behaviour change.\n\n"
            "## Acceptance\n- the pointer resolves\n")
    prd = client.post("/api/prds", json={"title": "Memory", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            _node("backend/app/services/memory.py"), _node("backend/app/routers/memory.py")])
        code_graph.describe_code(db, project_id=pid, prune=True,
                                 nodes=[_node("backend/app/routers/memory.py")])
    finally:
        db.close()
    dry = decompose(client, auth, prd["id"])
    touch = {p["section"]: p for p in dry["proposals"]}["Pointer"]["touchpoints"]
    assert touch[0] == "backend/app/services/memory.py"
    assert "backend/app/routers/memory.py" not in touch
    # Sibling tests follow the placed service only when the graph has them (GRPH-2712).
    # These two nodes are the whole graph, so a sibling read off this checkout's disk
    # (`backend/tests/test_memory*.py`) is not one of them, and neither is the router.
    known = {"backend/app/services/memory.py", "backend/app/routers/memory.py"}
    assert set(touch[1:]) <= set(prd_svc._sibling_tests(
        "backend/app/services/memory.py", known))


# ── GRPH-2028: a quoted plain word is not a file by its stem alone ─────────────────────────
_P106_SERVER_PROVIDER = (
    "A new credential kind `local_harness` (`base_url` = the bridge via "
    "`host.docker.internal`, `model` = `claude` or `grok`, `api_key` = the bridge token).")


def test_a_plain_word_is_not_a_file_by_its_stem_alone():
    """P106's "Server provider": `grok` and `model` are a credential field and its value.

    Sabotage: dropping the `_names_home_of` filter proposes `adapters/grok.py` and
    `activity/model.ts`, each the only file of its stem.
    """
    nodes = [_ns("fleet/src/gbfleet/adapters/grok.py"),
             _ns("web/src/features/activity/model.ts")]
    assert prd_svc._resolve_named_things(nodes, _P106_SERVER_PROVIDER) == []
    # The same word with that file's directory or package named still places it.
    out = prd_svc._resolve_named_things(nodes, "Add the `grok` adapter.")
    assert [p for _o, p, _e, _c in out] == ["fleet/src/gbfleet/adapters/grok.py"]
    out = prd_svc._resolve_named_things(nodes, "The `model` for the activity feed.")
    assert [p for _o, p, _e, _c in out] == ["web/src/features/activity/model.ts"]
    # A generic root (`web`, `src`, `features`) is not the file's home.
    assert prd_svc._resolve_named_things(nodes, "The web `model` in src features.") == []
    # A name that is not a plain word is still the file it names.
    out = prd_svc._resolve_named_things([_ns("backend/app/services/rule_toggles.py")],
                                        "Resolved by `rule_toggles`.")
    assert [p for _o, p, _e, _c in out] == ["backend/app/services/rule_toggles.py"]


def _files_line_paths(client, auth, monkeypatch, line: str) -> list[str]:
    """The touchpoints a dry run proposes for a section whose `Files:` line is `line`."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = (f"# Dotfiles\n\n## Settings\n\nThe checks change.\n\n{line}\n\n"
            "## Acceptance\n- the checks run\n")
    prd = client.post("/api/prds", json={"title": "Dotfiles", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    section = {p["section"]: p for p in dry["proposals"]}["Settings"]
    return section["touchpoints"]


def test_a_files_line_keeps_a_root_dotfile(client, auth, monkeypatch):
    """GRPH-3592. Sabotage: drop the dotfile alternative from `_FILES_PATH`."""
    paths = _files_line_paths(client, auth, monkeypatch,
                              "Files: `.gbagent.toml`, `.gitignore`")
    assert paths == [".gbagent.toml", ".gitignore"]


def test_a_files_line_ending_in_a_full_stop_keeps_its_last_path(client, auth, monkeypatch):
    """GRPH-3592. The stop sits outside the backticks, so one strip pass left a backtick."""
    paths = _files_line_paths(client, auth, monkeypatch,
                              "Files: `scripts/a.py`, `scripts/b.py`.")
    assert paths == ["scripts/a.py", "scripts/b.py"]


def test_a_files_line_keeps_the_underscores_of_a_name():
    """`__init__.py` is a name, `_x.py_` is emphasis."""
    assert prd_svc.piece_files("Files: __init__.py, _helpers.py, _a.py_") == [
        "__init__.py", "_helpers.py", "a.py"]
    assert prd_svc.piece_files("**Files:** __init__.py") == ["__init__.py"]


def test_a_touches_line_keeps_a_root_dotfile():
    """GRPH-3592. The `Touches:` pattern had the same gap as the `Files:` one."""
    assert prd_svc.section_touches("Touches: `.gbagent.toml`, `.gitignore`.") == [
        ".gbagent.toml", ".gitignore"]
