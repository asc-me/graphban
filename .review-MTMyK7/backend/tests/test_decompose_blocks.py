"""GRPH-2836 (PRD GRPH-P141): decompose groups a section's work into blocks from the graph."""
from app.services import prds as prd_svc
from tests.decompose_call import decompose, decompose_mcp

_MODELS = "backend/app/models/__init__.py"
_MIGRATION = "backend/alembic/versions/0297_drain_tokens.py"
_SERVICE = "backend/app/services/apikeys.py"
_CLI = "cli/src/graphban/drains.py"
_WEB = "web/src/lib/queries.ts"
_TEST = "backend/tests/test_apikeys.py"

_CLAUSES = [
    f"`DrainToken` is added to `{_MODELS}` with `{_MIGRATION}`",
    "`rotate_key` revokes outstanding tokens",
    "`token_command` prints the new token",
    f"`useDrainTokens` in `{_WEB}` lists them",
]


def _graph(client, auth, prd_id):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd_id).project_id
    owned = [(_MODELS, "ApiKey"), (_SERVICE, "rotate_key"), (_CLI, "token_command"), (_WEB, "useKeys")]
    files = [_MODELS, _SERVICE, _CLI, _WEB, _TEST]
    code_graph.describe_code(
        db, project_id=pid,
        nodes=[{"path": f, "kind": "file", "summary": f} for f in files],
        edges=[{"src": f, "dst": f"{f}::{n}", "type": "owns"} for f, n in owned]
        + [{"src": _SERVICE, "dst": _MODELS, "type": "imports"},
           {"src": _CLI, "dst": _SERVICE, "type": "calls"},
           {"src": _TEST, "dst": _SERVICE, "type": "imports"}])
    db.close()


def _decompose(client, auth, sections: dict[str, list[str]]) -> dict:
    body = "# Tokens\n\n" + "".join(
        f"## {name}\nThe work of {name}.\n\n### Acceptance\n"
        + "".join(f"- {c}\n" for c in clauses) + "\n"
        for name, clauses in sections.items())
    prd = client.post("/api/prds", json={"title": "Drain tokens", "body": body},
                      headers=auth).json()
    _graph(client, auth, prd["id"])
    return decompose(client, auth, prd["id"])


def _proposal(dry, section):
    return {p["section"]: p for p in dry["proposals"]}[section]


def test_a_spanning_section_is_one_block_with_its_clauses_pieces_and_symbols(client, auth):
    dry = _decompose(client, auth, {"Drain tokens": _CLAUSES})
    [block] = dry["blocks"]
    assert _proposal(dry, "Drain tokens")["blocks"] == [block["id"]]
    assert block["clauses"] == _CLAUSES
    by_layer = {p["layer"]: p for p in block["pieces"]}
    assert set(by_layer) == {"migration+model", "service", "CLI", "web data"}
    assert by_layer["migration+model"]["touchpoints"] == [
        f"{_MODELS}::DrainToken", f"{_MIGRATION}::upgrade"]
    assert by_layer["CLI"]["touchpoints"] == [f"{_CLI}::token_command"]
    assert by_layer["web data"]["touchpoints"] == [f"{_WEB}::useDrainTokens"]
    assert by_layer["service"]["touchpoints"] == [f"{_SERVICE}::rotate_key", _TEST]
    assert by_layer["service"]["check"] == {"kind": "test", "path": _TEST}
    assert by_layer["service"]["owner"] == "subagent"
    assert _MODELS in by_layer["service"]["neighbours"]
    # No named check, so it is not handed out.
    assert by_layer["web data"]["check"] is None
    assert by_layer["web data"]["owner"] == "parent"
    assert block["touchpoints"] == [t for p in block["pieces"] for t in p["touchpoints"]]
    assert all("::" in t for t in block["touchpoints"] if t != _TEST)
    assert all(len({t.split("::")[0] for t in p["touchpoints"]}) <= 3 for p in block["pieces"])
    assert _proposal(dry, "Drain tokens")["unplaced_symbols"] == []


def test_two_blocks_that_share_a_symbol_are_merged(client, auth):
    web = f"`useDrainTokens` in `{_WEB}` lists them"
    dry = _decompose(client, auth, {
        "Rotation": ["`rotate_key` revokes outstanding tokens", web],
        "Expiry": ["`rotate_key` sets the expiry",
                   f"`useExpiry` in `{_WEB}` shows it"],
    })
    shared = [b for b in dry["blocks"] if set(b["sections"]) == {"Rotation", "Expiry"}]
    [block] = shared
    assert block["touchpoints"].count(f"{_SERVICE}::rotate_key") == 1
    assert _proposal(dry, "Rotation")["blocks"] == _proposal(dry, "Expiry")["blocks"]


def test_unrelated_graph_symbols_are_separate_blocks(client, auth):
    """No shared symbol and no edge: nothing makes these change together."""
    dry = _decompose(client, auth, {"Two things": [
        "`rotate_key` revokes outstanding tokens",
        f"`useKeys` in `{_WEB}` sorts them",
        f"`ApiKey` in `{_MODELS}` gains an owner",
    ]})
    # The service and the model are joined by an import; the hook is its own one piece.
    [block] = dry["blocks"]
    assert block["clauses"] == ["`rotate_key` revokes outstanding tokens",
                                f"`ApiKey` in `{_MODELS}` gains an owner"]


def test_a_one_piece_section_stays_a_plain_item(client, auth):
    dry = _decompose(client, auth, {"Rotation": ["`rotate_key` revokes outstanding tokens"]})
    assert dry["blocks"] == []
    assert _proposal(dry, "Rotation")["blocks"] == []
    assert _proposal(dry, "Rotation")["unplaced_symbols"] == []


def test_an_unplaceable_symbol_is_listed_and_no_path_is_guessed(client, auth):
    dry = _decompose(client, auth, {"Rotation": [
        "`rotate_key` revokes outstanding tokens",
        "`sweep_tokens` deletes the expired ones",
    ]})
    [miss] = _proposal(dry, "Rotation")["unplaced_symbols"]
    assert miss["name"] == "sweep_tokens"
    [block] = dry["blocks"]
    [piece] = [p for p in block["pieces"] if p["unplaced"]]
    assert piece["unplaced"] == ["sweep_tokens"]
    assert piece["touchpoints"] == []
    assert piece["owner"] == "parent"
    assert not any("sweep_tokens" in t for t in block["touchpoints"])


# ── GRPH-3056: a block with an unplaced piece keeps the section's named paths ──────────
_SWEEP_TEST = "backend/tests/test_sweep_tokens.py"


def _filed_block(client, auth, clauses: list[str]) -> tuple[dict, dict, dict]:
    """`(proposal, dry run, filed block item)` for one section whose prose names two more files."""
    from tests.prd_approve import approve_id

    body = ("# Tokens\n\n## Rotation\n"
            f"The sweep lives beside `{_CLI}`; `{_SWEEP_TEST}` is a new file.\n\n"
            "### Acceptance\n" + "".join(f"- {c}\n" for c in clauses) + "\n")
    prd = client.post("/api/prds", json={"title": "Drain tokens", "body": body},
                      headers=auth).json()
    _graph(client, auth, prd["id"])
    dry = decompose(client, auth, prd["id"])
    approve_id(prd["id"])
    made = decompose(client, auth, prd["id"], create=True)
    from app.db import SessionLocal
    from app.models import Item

    db = SessionLocal()
    rows = [db.get(Item, iid) for iid in made["created"]]
    [block_item] = [{"title": i.title, "touchpoints": list(i.touchpoints)}
                    for i in rows if "— block" in i.title]
    db.close()
    return _proposal(dry, "Rotation"), dry, block_item


def test_a_block_with_an_unplaced_piece_carries_the_sections_named_paths(client, auth):
    proposal, dry, item = _filed_block(client, auth, [
        "`rotate_key` revokes outstanding tokens",
        "`sweep_tokens` deletes the expired ones",
    ])
    [block] = dry["blocks"]
    assert any(p["unplaced"] for p in block["pieces"])
    # The graph did not place these; the section named them.
    assert _SWEEP_TEST in proposal["touchpoints"] and _SWEEP_TEST not in block["touchpoints"]
    assert _CLI in proposal["touchpoints"]
    assert set(proposal["touchpoints"]) <= set(item["touchpoints"])
    assert set(block["touchpoints"]) <= set(item["touchpoints"])


def test_a_block_with_every_piece_placed_keeps_only_its_own_touchpoints(client, auth):
    proposal, dry, item = _filed_block(client, auth, _CLAUSES)
    [block] = dry["blocks"]
    assert not any(p["unplaced"] for p in block["pieces"])
    assert _SWEEP_TEST in proposal["touchpoints"]
    assert item["touchpoints"] == block["touchpoints"]


# ---- GRPH-3057: a split section's new file reaches every piece, and orders them ---------
#
# "Asking for a review" split into two pieces. Its opening paragraph named two new files;
# that paragraph went to part 1, and part 2 (the same tool's behaviour) got neither file
# and no order against part 1, so it was ready before the file it extends existed.
# Sabotage: drop the `share_created_files` call from the proposal assembly; the first
# test goes red on part 2's touchpoints and its `depends_on_piece`.

_NEW_SVC = "backend/app/services/outside_review.py"
_NEW_TEST = "backend/tests/test_outside_review.py"
_FLEET = "backend/app/services/fleet.py"
_MCP = "backend/app/mcp_server.py"


def _review_graph(project_id: str) -> None:
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    files = [_FLEET, _MCP, "backend/tests/test_fleet.py"]
    code_graph.describe_code(
        db, project_id=project_id,
        nodes=[{"path": f, "kind": "file", "summary": f} for f in files]
        + [{"path": f"{_FLEET}::sign_off", "kind": "symbol", "summary": "sign off"}],
        edges=[{"src": _FLEET, "dst": f"{_FLEET}::sign_off", "type": "owns"}])
    db.close()


def _split_review(client, auth, tool: str, behaviour: str):
    body = (
        "# Review Spec\n\n## Asking for a review\n"
        f"### Tool\n{tool}\n\n### Behaviour\n{behaviour}\n\n"
        "## Acceptance criteria\n"
        "### Tool\n- the tool is registered\n- the tool is tested\n"
        "### Behaviour\n- sign off refuses an unreviewed item\n"
        "- sign off names the reviewer\n")
    prd = client.post("/api/prds", json={"title": "Review Spec", "body": body,
                                        "project_id": "core"}, headers=auth).json()
    _review_graph("core")
    dry = decompose(client, auth, prd["id"])
    work = next(p for p in dry["proposals"] if p["section"] == "Asking for a review")
    return prd, {s["heading"]: s for s in work["sub_items"]}


def _files(sub) -> set[str]:
    return {t.split("::", 1)[0] for t in sub["touchpoints"]}


def test_a_new_file_the_opening_paragraph_names_reaches_the_later_piece(client, auth):
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Item, Link
    from tests.prd_approve import approve_id

    prd, subs = _split_review(
        client, auth,
        f"A new `{_NEW_SVC}` holds the tool, registered in `{_MCP}` and tested in "
        f"a new `{_NEW_TEST}`.",
        f"`sign_off` in `{_FLEET}` refuses an item nobody else reviewed.")
    tool, behaviour = subs["Tool"], subs["Behaviour"]
    assert {_NEW_SVC, _NEW_TEST} <= _files(tool)
    assert tool["creates_files"] == [_NEW_SVC, _NEW_TEST]
    assert {_NEW_SVC, _NEW_TEST, _FLEET} <= _files(behaviour)
    # Carrying the creator's file is not a borrowed path: part 2 stays claimable.
    assert _NEW_SVC not in (behaviour.get("touchpoints_inherited_paths") or [])
    assert "no evidence" not in (behaviour["blocker"] or "")
    assert any("created by piece Tool" in e["evidence"]
               for e in behaviour["touchpoint_evidence"] if e["path"] == _NEW_SVC)
    assert tool["depends_on_piece"] is None
    assert behaviour["depends_on_piece"] == "Tool"

    approve_id(prd["id"])
    key = client.post("/api/api-keys", json={"name": "split-new", "project_id": "core"},
                      headers=auth).json()["plaintext"]
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Asking for a review": ["Tool", "Behaviour"]}})["structuredContent"]
    db = SessionLocal()
    try:
        rows = [db.get(Item, i) for i in made["created"]]
        by = {r.title.split(" — ")[1]: r for r in rows
              if r.prd_section == "Asking for a review"}
        one, two = by["Tool"], by["Behaviour"]
        assert {_NEW_SVC, _NEW_TEST} <= {t.split("::", 1)[0] for t in two.touchpoints}
        deps = db.scalars(select(Link).where(
            Link.type == "dependency", Link.a == two.id, Link.b == one.id)).all()
        assert len(deps) == 1 and _NEW_SVC in deps[0].reason
        assert not db.scalars(select(Link).where(
            Link.type == "dependency", Link.a == one.id, Link.b == two.id)).all()
    finally:
        db.close()


def test_a_creator_folded_into_the_remainder_is_still_built_first(client, auth):
    # `splits` names only the later piece, so Tool is filed inside the remainder. The
    # dry run already gave Behaviour the new files; taking "the first piece that carries
    # the file" for the creator then filed the remainder waiting on Behaviour.
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Item, Link
    from tests.prd_approve import approve_id

    prd, subs = _split_review(
        client, auth,
        f"A new `{_NEW_SVC}` holds the tool, registered in `{_MCP}` and tested in "
        f"a new `{_NEW_TEST}`.",
        f"`sign_off` in `{_FLEET}` refuses an item nobody else reviewed.")
    assert subs["Behaviour"]["depends_on_piece"] == "Tool"
    approve_id(prd["id"])
    key = client.post("/api/api-keys", json={"name": "split-rem", "project_id": "core"},
                      headers=auth).json()["plaintext"]
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Asking for a review": ["Behaviour"]}})["structuredContent"]
    db = SessionLocal()
    try:
        rows = [db.get(Item, i) for i in made["created"]]
        by = {r.title.split(" — ")[1]: r for r in rows
              if r.prd_section == "Asking for a review"}
        assert set(by) == {"Behaviour", "remainder"}
        behaviour, rest = by["Behaviour"], by["remainder"]
        assert {_NEW_SVC, _NEW_TEST} <= {t.split("::", 1)[0] for t in rest.touchpoints}
        ids = {behaviour.id, rest.id}
        deps = db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids))).all()
        assert [(l.a, l.b) for l in deps] == [(behaviour.id, rest.id)]
        assert "which piece remainder creates" in deps[0].reason
    finally:
        db.close()


def test_the_rebuilt_remainder_keeps_what_it_and_its_pieces_create(client, auth):
    from app.db import SessionLocal

    made = client.post("/api/prds", json={"title": "Rem", "body": "# Rem\n\n## Work\nx\n",
                                         "project_id": "core"}, headers=auth).json()
    db = SessionLocal()
    try:
        prd = db.get(prd_svc.Prd, made["id"])
        pr = {"section": "Work", "touchpoints": ["new.py", "c.py"],
              "_level_clauses": ["it works"],
              # The remainder the dry run offered was itself a creator.
              "_remainder_creators": [{"creates_files": ["new.py", "gone.py"]}]}
        left = [{"heading": "One", "_gbody": "one", "_own_clauses": ["one is done"],
                 "touchpoints": ["a.py"], "creates_files": ["a.py"]}]
        rem = prd_svc._remainder_piece(prd, pr, left, "")
        # Only a file the remainder carries: `gone.py` is on none of its touchpoints.
        assert rem["creates_files"] == ["a.py", "new.py"]
        other = {"heading": "Two", "touchpoints": ["a.py", "new.py"]}
        assert prd_svc._creators([other, rem]) == {"a.py": 1, "new.py": 1}
        plain = prd_svc._remainder_piece(
            prd, {"section": "Work", "touchpoints": ["c.py"]},
            [{"heading": "One", "_gbody": "one", "_own_clauses": ["one is done"],
              "touchpoints": ["a.py"]}], "")
        assert "creates_files" not in plain
    finally:
        db.close()


def test_a_split_that_names_no_new_file_adds_no_dependency(client, auth):
    _prd, subs = _split_review(
        client, auth,
        f"The tool is registered in `{_MCP}`.",
        f"`sign_off` in `{_FLEET}` refuses an item nobody else reviewed.")
    assert not any(s.get("creates_files") for s in subs.values())
    assert [s["depends_on_piece"] for s in subs.values()] == [None, None]
    assert _MCP not in _files(subs["Behaviour"])


def test_the_creator_comes_first_even_when_it_is_the_later_piece():
    # Piece 1 needs what piece 2 creates; both also share an existing file. The
    # creates pair wins, and the consecutive pair that would run the other way is dropped.
    deps = prd_svc._split_file_deps(
        [["a.py", "new.py"], ["a.py", "new.py"], ["new.py"]], {"new.py": 1})
    assert deps == [(0, 1), (2, 1)]
    assert prd_svc._split_file_deps([["a.py"], ["b.py"]], {}) == []


# ---- GRPH-3593: a block's check is a test pytest collects, never a tests/ helper --------
_DECOY = "backend/tests/decoy.py"


def _graph_with_helper(client, auth, prd_id):
    from app.db import SessionLocal
    from app.services import code_graph

    _graph(client, auth, prd_id)
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd_id).project_id
    code_graph.describe_code(
        db, project_id=pid,
        nodes=[{"path": _DECOY, "kind": "file", "summary": _DECOY}],
        edges=[{"src": _DECOY, "dst": _SERVICE, "type": "imports"}])
    db.close()


def _blocks_with_helper(client, auth, clauses, intro=""):
    body = ("# Tokens\n\n## Drain tokens\n" + intro + "\n\n### Acceptance\n"
            + "".join(f"- {c}\n" for c in clauses) + "\n")
    prd = client.post("/api/prds", json={"title": "Drain tokens", "body": body},
                      headers=auth).json()
    _graph_with_helper(client, auth, prd["id"])
    return decompose(client, auth, prd["id"])


def test_a_helper_under_tests_is_never_a_blocks_check(client, auth):
    dry = _blocks_with_helper(client, auth, _CLAUSES, "The work of tokens.")
    pieces = [p for b in dry["blocks"] for p in b["pieces"]]
    assert pieces
    for p in pieces:
        assert (p["check"] or {}).get("path") != _DECOY
        assert _DECOY not in p["touchpoints"]


def test_a_test_file_the_section_names_is_the_blocks_check(client, auth):
    dry = _blocks_with_helper(client, auth, _CLAUSES,
                              f"Files: `{_SERVICE}`, `{_DECOY}`, `{_TEST}`")
    [service] = [p for b in dry["blocks"] for p in b["pieces"] if p["layer"] == "service"]
    assert service["check"] == {"kind": "test", "path": _TEST}
