"""GRPH-2887 (PRD GRPH-P141): `create=True` files a proposed block as one item that carries
its `block` record, and the drain's own reader reads that record back."""
import importlib.util
import sys
from pathlib import Path

import pytest

from app.services import blocks as blocks_svc
from app.services import prds as prd_svc
from app.services.fleet import parse_acceptance
from tests.test_decompose_blocks import _CLAUSES, _MODELS, _WEB, _graph

_BLOCK_PY = Path(__file__).resolve().parents[2] / "fleet" / "src" / "gbfleet" / "block.py"

_ROTATION = ["`rotate_key` revokes outstanding tokens", f"`useDrainTokens` in `{_WEB}` lists them"]
#: Over the size limit, in two pieces that each have a clause of their own.
_BIG = "\n\n".join(
    f"### {h}\n{'Words about it. ' * 200}\n\nAcceptance:\n- {h} is done"
    for h in ("One", "Two"))
_EXPIRY = ["`rotate_key` sets the expiry", f"`useExpiry` in `{_WEB}` shows it"]


@pytest.fixture(scope="module")
def drain():
    """gbfleet's reader, loaded from its file: the backend venv does not install gbfleet."""
    spec = importlib.util.spec_from_file_location("_gbfleet_block", _BLOCK_PY)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    yield module
    del sys.modules[spec.name]


def _body(sections: dict[str, list[str]], lead: dict[str, str] | None = None) -> str:
    return "# Tokens\n\n" + "".join(
        f"## {name}\n{(lead or {}).get(name, f'The work of {name}.')}\n\n### Acceptance\n"
        + "".join(f"- {c}\n" for c in clauses) + "\n"
        for name, clauses in sections.items())


def _prd(client, auth, body: str) -> str:
    from app.db import SessionLocal

    prd = client.post("/api/prds", json={"title": "Drain tokens", "body": body},
                      headers=auth).json()
    _graph(client, auth, prd["id"])
    db = SessionLocal()
    db.get(prd_svc.Prd, prd["id"]).status = "approved"
    db.commit()
    db.close()
    return prd["id"]


def _run(prd_id: str, **kwargs) -> tuple[dict, list[dict]]:
    """`(reply, filed items)` of one decompose."""
    from app.db import SessionLocal
    from app.models import Item

    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, db.get(prd_svc.Prd, prd_id), **kwargs)
        rows = [db.get(Item, i) for i in out["created"]]
        return out, [{"id": r.id, "key": r.key, "title": r.title, "description": r.description,
                      "touchpoints": r.touchpoints, "status": r.status, "blocker": r.blocker,
                      "section": r.prd_section} for r in rows]
    finally:
        db.close()


def _coverage(prd_id: str) -> dict:
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        return prd_svc.coverage(db, db.get(prd_svc.Prd, prd_id))
    finally:
        db.close()


def _same_block(read, proposed: dict) -> None:
    assert [(p.id, list(p.touchpoints), p.owner) for p in read.pieces] == [
        (p["id"], p["touchpoints"], p["owner"]) for p in proposed["pieces"]]


def test_a_block_is_one_item_the_drain_reads_back(client, auth, drain):
    prd = _prd(client, auth, _body({"Drain tokens": _CLAUSES}))
    dry, none = _run(prd)
    assert none == []
    [proposed] = dry["blocks"]
    assert {p["owner"] for p in proposed["pieces"]} == {"subagent", "parent"}

    _out, [item] = _run(prd, create=True)
    assert item["touchpoints"] == proposed["touchpoints"]
    assert (item["status"], item["blocker"]) == ("backlog", "")
    _same_block(drain.block_of(item), proposed)
    # The section's own list is not carried beside the block's: each clause is there once.
    assert parse_acceptance(item["description"])[0] == _CLAUSES
    assert "The work of Drain tokens." in item["description"]
    assert _run(prd)[0]["proposals"] == []


def test_a_section_with_no_block_is_filed_as_today(client, auth, drain):
    prd = _prd(client, auth, _body({"Rotation": _ROTATION[:1]}))
    [proposal] = _run(prd)[0]["proposals"]
    _out, [item] = _run(prd, create=True)
    assert item["title"] == proposal["title"] == "Implement: Rotation"
    assert item["description"] == proposal["description"]
    assert item["touchpoints"] == proposal["touchpoints"]
    assert drain.block_of(item) is None


def test_a_block_across_sections_is_one_item_that_covers_them_all(client, auth, drain):
    prd = _prd(client, auth, _body({"Rotation": _ROTATION, "Expiry": _EXPIRY}))
    [proposed] = _run(prd)[0]["blocks"]
    assert proposed["sections"] == ["Rotation", "Expiry"]
    _out, [item] = _run(prd, create=True)
    _same_block(drain.block_of(item), proposed)
    assert "The work of Rotation." in item["description"]
    assert "The work of Expiry." in item["description"]

    cov = _coverage(prd)
    assert cov["gaps"] == []
    assert cov["total_items"] == 1
    assert {s["section"]: s["item_ids"] for s in cov["sections"]} == {
        "Rotation": [item["key"]], "Expiry": [item["key"]]}
    assert {d["state"] for s in cov["sections"] for d in s["drift"]} == {"agrees"}
    # Filed again, the second section would be built twice.
    again, filed = _run(prd, create=True)
    assert (again["proposals"], filed) == ([], [])


def test_an_edit_to_any_section_of_a_block_is_drift(client, auth):
    from app.db import SessionLocal

    prd = _prd(client, auth, _body({"Rotation": _ROTATION, "Expiry": _EXPIRY}))
    _run(prd, create=True)
    db = SessionLocal()
    row = db.get(prd_svc.Prd, prd)
    row.body = row.body.replace("The work of Expiry.", "Other work.")
    db.commit()
    db.close()
    assert {d["state"] for s in _coverage(prd)["sections"] for d in s["drift"]} == {"drifted"}


def test_clauses_no_block_carries_go_on_a_plain_item_beside_it(client, auth, drain):
    alone = f"`useKeys` in `{_WEB}` sorts them"
    prd = _prd(client, auth, _body({"Two things": [
        "`rotate_key` revokes outstanding tokens", alone,
        f"`ApiKey` in `{_MODELS}` gains an owner"]}))
    [proposed] = _run(prd)[0]["blocks"]
    _out, [block, beside] = _run(prd, create=True)
    _same_block(drain.block_of(block), proposed)
    assert alone not in parse_acceptance(block["description"])[0]
    assert drain.block_of(beside) is None
    assert parse_acceptance(beside["description"])[0] == [alone]
    # A plain item is filed on files, as today; only a block carries `file::symbol`.
    assert beside["touchpoints"] == [_WEB]
    assert block["key"] in beside["description"]


def test_a_piece_labelled_clause_is_the_blocks_too_and_on_one_item_only(client, auth, drain):
    """Clauses under an `Acceptance:` label in the body are the section's (GRPH-2268)."""
    alone = f"`useKeys` in `{_WEB}` sorts them"
    lead = (f"**Rotate.** Words.\n\nAcceptance:\n- `rotate_key` revokes the tokens,\n"
            f"  even the expired ones\n\n**Sort.** More words.\n\nAcceptance:\n- {alone}\n\n")
    prd = _prd(client, auth, _body(
        {"Two things": [f"`ApiKey` in `{_MODELS}` gains an owner"]}, {"Two things": lead}))
    [proposed] = _run(prd)[0]["blocks"]
    assert len(proposed["clauses"]) == 2
    _out, [block, beside] = _run(prd, create=True)
    _same_block(drain.block_of(block), proposed)
    for item, want in ((block, set(proposed["clauses"])), (beside, {alone})):
        clauses, unreadable = parse_acceptance(item["description"])
        assert (set(clauses), len(clauses), unreadable) == (want, len(want), [])
        assert "More words." in item["description"]
    # A wrapped bullet keeps its second line on the item that carries it, and only there.
    assert "even the expired ones" in block["description"]
    assert "even the expired ones" not in beside["description"]


def test_a_dependency_between_sections_lands_on_the_block(client, auth):
    prd = _prd(client, auth, _body({
        "Rotation": _ROTATION, "Expiry": _EXPIRY,
        "Printing": ["`token_command` prints the new token"]}))
    add = [{"section": "Printing", "depends_on": s} for s in ("Rotation", "Expiry")]
    add.append({"section": "Expiry", "depends_on": "Rotation"})
    out, [block, plain] = _run(prd, create=True, add_links=add)
    # One link, though both sections of the block are named, and none from it to itself.
    assert [(e["a"], e["b"]) for e in out["links"]] == [(plain["key"], block["key"])]


def test_a_cycle_a_block_closes_is_reported_and_everything_is_still_filed(client, auth):
    prd = _prd(client, auth, _body({
        "Rotation": _ROTATION, "Printing": ["`token_command` prints the new token"],
        "Expiry": _EXPIRY}))
    out, items = _run(prd, create=True, add_links=[
        {"section": "Printing", "depends_on": "Rotation"},
        {"section": "Expiry", "depends_on": "Printing"}])
    assert len(items) == 2
    assert len(out["links"]) == 1
    assert [e["section"] for e in out["links_skipped"]] == ["Expiry"]


def test_a_quoted_block_in_the_section_is_not_a_second_record(client, auth, drain):
    prd = _prd(client, auth, _body(
        {"Drain tokens": _CLAUSES}, {"Drain tokens": "Like:\n\n```block\n{}\n```\n"}))
    [proposed] = _run(prd)[0]["blocks"]
    _out, [item] = _run(prd, create=True)
    _same_block(drain.block_of(item), proposed)


def test_a_split_the_caller_named_is_filed_instead_of_the_block(client, auth, drain):
    prd = _prd(client, auth, _body({"Drain tokens": _CLAUSES}, {"Drain tokens": _BIG}))
    dry, _none = _run(prd)
    assert len(dry["blocks"]) == 1
    assert dry["proposals"][0]["sub_items"], "the section must be offered as a split"
    _out, items = _run(prd, create=True, splits={"Drain tokens": ["One", "Two"]})
    assert len(items) >= 2
    assert [drain.block_of(i) for i in items] == [None] * len(items)


def test_an_oversized_section_with_a_block_is_the_block(client, auth, drain):
    prd = _prd(client, auth, _body({"Drain tokens": _CLAUSES}, {"Drain tokens": _BIG}))
    [proposed] = _run(prd)[0]["blocks"]
    out, [item] = _run(prd, create=True)
    _same_block(drain.block_of(item), proposed)
    assert out["unfiled_pieces"] == []


def test_touchpoints_the_caller_typed_are_kept_on_the_block(client, auth):
    prd = _prd(client, auth, _body({"Drain tokens": _CLAUSES}))
    [proposed] = _run(prd)[0]["blocks"]
    _out, [item] = _run(prd, create=True, touchpoints={"Drain tokens": ["docs/tokens.md"]})
    assert item["touchpoints"] == [*proposed["touchpoints"], "docs/tokens.md"]


def test_only_a_readable_record_that_names_the_items_section_is_believed():
    from types import SimpleNamespace

    text = blocks_svc.record({"sections": ["Rotation", "Expiry"], "pieces": []})
    item = SimpleNamespace(prd_section="Rotation", description=text)
    assert prd_svc.item_sections(item) == ["Rotation", "Expiry"]
    item.prd_section = "Elsewhere"
    assert prd_svc.item_sections(item) == ["Elsewhere"]
    assert blocks_svc.recorded_sections("```block\nnot json\n```") == []
    assert blocks_svc.recorded_sections("plain") == []
