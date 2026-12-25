"""GRPH-2836 (PRD GRPH-P141): decompose groups a section's work into blocks from the graph."""
from app.services import prds as prd_svc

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
    return client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()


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
_NEW_TEST = "backend/tests/test_sweep_tokens.py"


def _filed_block(client, auth, clauses: list[str]) -> tuple[dict, dict, dict]:
    """`(proposal, dry run, filed block item)` for one section whose prose names two more files."""
    from tests.prd_approve import approve_id

    body = ("# Tokens\n\n## Rotation\n"
            f"The sweep lives beside `{_CLI}`; `{_NEW_TEST}` is a new file.\n\n"
            "### Acceptance\n" + "".join(f"- {c}\n" for c in clauses) + "\n")
    prd = client.post("/api/prds", json={"title": "Drain tokens", "body": body},
                      headers=auth).json()
    _graph(client, auth, prd["id"])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    approve_id(prd["id"])
    made = client.post(f"/api/prds/{prd['id']}/decompose?create=true", headers=auth).json()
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
    assert _NEW_TEST in proposal["touchpoints"] and _NEW_TEST not in block["touchpoints"]
    assert _CLI in proposal["touchpoints"]
    assert set(proposal["touchpoints"]) <= set(item["touchpoints"])
    assert set(block["touchpoints"]) <= set(item["touchpoints"])


def test_a_block_with_every_piece_placed_keeps_only_its_own_touchpoints(client, auth):
    proposal, dry, item = _filed_block(client, auth, _CLAUSES)
    [block] = dry["blocks"]
    assert not any(p["unplaced"] for p in block["pieces"])
    assert _NEW_TEST in proposal["touchpoints"]
    assert item["touchpoints"] == block["touchpoints"]
