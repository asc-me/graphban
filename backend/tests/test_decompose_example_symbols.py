"""Quoted example symbols are not touchpoints; a subsystem named in prose is (GRPH-2756).

GRPH-P141's "Blocks from the code graph" was given ``drain.py`` and ``apikeys.py``
because the section names ``DrainToken`` and ``rotate_key`` inside a quoted example
of a piece's job. The function the section changes, ``decompose`` in
``backend/app/services/prds.py``, is written in prose ("decompose lists",
"decompose says") and was not proposed.

The section text below is that section of GRPH-P141 (body_hash ce0cbf2a3a46e43d),
embedded so the test does not read the ledger.

Sabotage: stop calling ``_prose_subsystem_files`` from ``propose_touchpoints``.
The P141 proposal no longer contains ``prds.py``. Stop blanking quoted spans in
``_named_things`` and the example symbols come back as touchpoints. Drop
``skipped_examples`` from the proposal and the skip is not listed.
"""
from pathlib import Path
from types import SimpleNamespace

from app.services import prds as prd_svc

_PRDS = "backend/app/services/prds.py"
_DRAIN = "backend/app/models/drain.py"
_KEYS = "backend/app/routers/apikeys.py"
_SECTION = "Blocks from the code graph"

# GRPH-P141, "Blocks from the code graph", verbatim, plus the clauses under that heading.
_P141 = """# Build PRDs in blocks

## Problem

Decompose turns each PRD section into one item.

## Blocks from the code graph

1. For each section, decompose lists the code-graph symbols the section's acceptance clauses need: existing symbols it changes and new ones it names (a new module, migration or route), each as a `file::symbol` path.
2. It groups those symbols into blocks by acceptance clause and by the graph's edges. A clause and the symbols it needs form one block, and two blocks that share a symbol become one.
3. Each block records its acceptance clauses, its full touchpoint set (the union of its pieces), and its pieces. Each piece is a few symbols with one stated job ("add `DrainToken` model and migration 0297", "test `rotate_key` revokes outstanding tokens").
4. A section whose block is one piece stays a plain item, as today.
5. When the graph cannot place a symbol the section needs, decompose says so on the proposal and does not guess a path. The block still goes out, with that piece marked unplaced.
6. Owner decision (2026-12-22), unplaced pieces: The frontier block parent keeps any unplaced piece for itself, names the path in the piece's child item, and never hands it to a cheap subagent. The planner is asked only if the parent can't place it either. The rest of the block keeps going.
7. Owner decision (2026-12-22), piece size: A piece has one job and is checked by one test or one generated-file check. It stays in one layer, at most 3 files including its test. Its brief lists the code-graph neighbours it needs. The parent raises a piece's tier when the scorer's record for that kind of piece on cheap is below the floor. Anything bigger is the parent's own work.
8. Owner decision (2026-12-22), layers: Layers are: migration+model, service, router/schema, fleet module, CLI, web data (api/queries/types), web component, docs/generated. A model plus its migration is one layer; a model plus a router is two pieces. The 3-file cap is a hard limit on top.
9. Owner decision (2026-12-22), the check: Each piece names its check. A test, which counts in its 3 files or is an existing test the piece names. Or a generator run, which passes when regenerating from the piece's commit gives an empty diff, like the existing generator tests. A piece without a named check isn't handed out.

## Acceptance

### Blocks from the code graph
- Decompose on a PRD whose section spans a migration, backend, CLI and web proposes one block with that section's clauses, its pieces, and `file::symbol` touchpoints for each piece.
- Two candidate blocks that share a symbol are merged into one block.
- A section whose work is one piece is proposed as a plain item, as today.
- A symbol the graph cannot place is listed on the proposal as unplaced, and no path is guessed for it.
"""

_NODES = [
    {"path": _PRDS, "kind": "file", "summary": "decompose proposes touchpoints."},
    {"path": _DRAIN, "kind": "file", "summary": "DrainToken model."},
    {"path": _KEYS, "kind": "file", "summary": "rotate_key revokes a key."},
]
_EDGES = [
    {"src": _PRDS, "dst": f"{_PRDS}::decompose", "type": "owns"},
    {"src": _DRAIN, "dst": f"{_DRAIN}::DrainToken", "type": "owns"},
    {"src": _KEYS, "dst": f"{_KEYS}::rotate_key", "type": "owns"},
]


def _ns(path, summary=""):
    return SimpleNamespace(path=path, kind="file", name="", summary=summary)


def _es(src, dst, type_="owns"):
    return SimpleNamespace(src=src, dst=dst, type=type_)


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(prd_id, nodes, edges):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=nodes, edges=edges)
    finally:
        db.close()


def _why_skipped(proposal):
    return {row["name"]: row["why"] for row in proposal["skipped_examples"]}


def test_a_name_only_in_an_example_is_skipped_and_a_changed_name_still_matches():
    """Both cases, on the resolver: an example-only symbol places nothing, and a
    symbol the section changes still places its file.

    ``rotate_key`` is backticked as the work and again inside the example.
    ``DrainToken`` appears only in the example. Sabotage: leave quoted spans in
    ``_named_things``. ``DrainToken`` places ``drain.py`` and is not example-only.
    """
    nodes = [_ns(_DRAIN), _ns(_KEYS)]
    edges = [_es(_DRAIN, f"{_DRAIN}::DrainToken"), _es(_KEYS, f"{_KEYS}::rotate_key")]
    text = (
        "Rotate\n"
        "`rotate_key` revokes outstanding tokens.\n"
        "Each piece is one job (\"add `DrainToken` model and migration 0297\", "
        "\"test `rotate_key` revokes outstanding tokens\").\n"
    )
    out = prd_svc._resolve_named_things(nodes, text, edges=edges)
    paths = [path for _order, path, _evidence, _create in out]
    assert paths == [_KEYS], out
    assert _DRAIN not in paths
    assert prd_svc._example_only_symbols(text) == ["DrainToken"]


def test_p141_blocks_section_proposes_decompose_not_the_example_symbols(
        client, auth, monkeypatch):
    """A dry run of GRPH-P141's section proposes ``prds.py`` and neither example file.

    The proposal lists ``DrainToken`` and ``rotate_key`` as skipped because each
    is an example. Sabotage: do not call ``_prose_subsystem_files`` from
    ``propose_touchpoints``. ``prds.py`` is absent. Drop ``skipped_examples``
    and the skip is not on the proposal.
    """
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "Blocks", "body": _P141},
                      headers=auth).json()
    _describe(prd["id"], _NODES, _EDGES)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    blocks = {p["section"]: p for p in dry["proposals"]}[_SECTION]
    files = [t.split("::", 1)[0] for t in blocks["touchpoints"]]
    assert _PRDS in files, blocks["touchpoints"]
    assert _DRAIN not in files, blocks["touchpoints"]
    assert _KEYS not in files, blocks["touchpoints"]
    skipped = _why_skipped(blocks)
    assert skipped["DrainToken"] == "skipped because it is an example"
    assert skipped["rotate_key"] == "skipped because it is an example"
    evidence = " ".join(e["evidence"] for e in blocks["touchpoint_evidence"])
    assert "in prose" in evidence, blocks["touchpoint_evidence"]


# GRPH-2808. The corpus copy of GRPH-P136, against the files its dry run was given.
_P136 = Path(__file__).resolve().parent / "fixtures" / "prds" / "GRPH-P136.md"
_MODELS = "backend/app/models/__init__.py"
_RULE_PACK = "backend/app/services/rule_pack.py"
_RULE_PACK_TEST = "backend/tests/test_rule_pack.py"
_LOCK = "fleet/src/gbfleet/lock.py"


def test_p136_origin_is_reported_with_no_touchpoints_not_given_unrelated_files(
        client, auth, monkeypatch):
    """"The wire contract names the Origin app JWT" is not `rule_pack.contract`.

    Origin also reads `expires_at` and gives `repo_url` a value, which changes no model.
    Nothing else places a file, so the section is listed in ``no_touchpoints``. "A drain
    whose holder returns 403" is the same noun case under "Drains and CI".
    Sabotage: drop the `_CLAUSE_OPENS` check and rule_pack.py is back; drop the
    `_field_only_read` call and the models file is, so Origin leaves ``no_touchpoints``.
    """
    _quiet_search(monkeypatch)
    body = _P136.read_text(encoding="utf-8").split("\n\n", 1)[1]
    prd = client.post("/api/prds", json={"title": "Marketplace", "body": body},
                      headers=auth).json()
    files = [_MODELS, _RULE_PACK, _RULE_PACK_TEST, _LOCK]
    _describe(prd["id"], [{"path": p, "kind": "file", "summary": ""} for p in files], [
        {"src": _RULE_PACK, "dst": f"{_RULE_PACK}::contract", "type": "owns"},
        {"src": _LOCK, "dst": f"{_LOCK}::holder", "type": "owns"},
        {"src": _MODELS, "dst": f"{_MODELS}::Project.repo_url", "type": "owns"},
        {"src": _MODELS, "dst": f"{_MODELS}::ApiKey.expires_at", "type": "owns"},
    ])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    assert by["Origin"]["touchpoints"] == [], by["Origin"]["touchpoint_evidence"]
    assert "Origin" in dry["no_touchpoints"]
    assert _LOCK not in by["Drains and CI"]["touchpoints"]
    # The installation stores `repo_url` on a grant: that mention is still work.
    assert _MODELS in by["The installation"]["touchpoints"]


def test_a_plain_word_is_the_function_only_where_it_opens_its_clause():
    names = prd_svc._prose_subsystem_names
    for text in ("decompose lists the symbols.", "- Decompose says so.",
                 "When a symbol is missing, decompose says so.",
                 "The reply is empty when decompose returns nothing."):
        assert [n.lower() for n in names(text)] == ["decompose"], text
    for text in ("The wire contract names the JWT.", "A contract holds it.",
                 "A drain whose holder returns 403 stops.", "Its `x` contract says so."):
        assert names(text) == [], text
    # Not an English word, so a modifier before it changes nothing.
    assert names("The service run_drain returns it.") == ["run_drain"]


def test_a_model_field_is_read_only_when_every_mention_is_a_value():
    read = prd_svc._field_only_read
    assert read("A `repo_url` of `cursor.com/x` fails. It keeps `repo_url` on the host.",
                "repo_url")
    assert read("It mints past `expires_at`.", "expires_at")
    assert not read("It mints past `expires_at`. Add `expires_at` to the token.", "expires_at")
    assert not read("Rename `repo_url` to `remote`.", "repo_url")
    assert not read("Nothing names the field.", "repo_url")
