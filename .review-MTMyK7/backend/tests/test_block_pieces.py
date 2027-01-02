"""GRPH-2840 — the pieces of a block as its child items, and the cells measured from them."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models import AttemptTelemetry, BlockPiece, Delegation, HarnessRollup, Item
from app.services import blocks, harness, items as items_svc, keys
from app.services import delegation as dsvc
from app.services import pieces as psvc

MODEL, SCHEMA, DOC = "backend/app/models/__init__.py::Drain", "web/src/lib/api.ts", "docs/mcp.md"


def _record(ids=("P1", "P2", "P3")) -> str:
    where = {"P1": [MODEL], "P2": [SCHEMA], "P3": [DOC]}
    return blocks.record({"id": "B1", "pieces": [
        {"id": p, "job": f"build {p}", "touchpoints": where[p]} for p in ids]})


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Pieces"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={
        "name": "shared", "project_id": proj, "scopes": ["read", "write", "gate"]},
        headers=auth).json()["plaintext"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _mcp(client, key, name, args):
    got = client.post("/api/mcp", headers={"X-API-Key": key}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args}}).json()["result"]
    assert not got.get("isError"), got
    return got["structuredContent"]


@pytest.fixture()
def held(client, key, db):
    """`(item, planner id, item key)`: a block delegated to and claimed by one parent."""
    def reg(label, **kw):
        return _mcp(client, key, "register_agent", {"label": label, "branch": "gb/t", **kw})["agent_id"]

    planner = reg("planner")
    parent = reg("parent", parent_agent_id=planner,
                 capabilities={"vendor": "anthropic", "model": "opus", "tier": "frontier"})
    ref = _mcp(client, key, "create_item", {
        "title": "a block", "status": "next", "touchpoints": [MODEL, SCHEMA, DOC],
        "description": _record()})["id"]
    _mcp(client, key, "delegate", {"id": ref, "lane": "mixed", "tier": "frontier",
                                   "agent_id": planner})
    _mcp(client, key, "claim_next", {"agent_id": parent})
    item = db.get(Item, keys.resolve_item(db, ref))
    assert item.claimed_by == parent
    return item, planner, ref


def _sub(piece, aid, state="done", **kw):
    return {"piece": piece, "id": aid, "state": state, "tier": "cheap", "vendor": "anthropic",
            "model": "haiku", "adapter": "claude", **kw}


def _views(db, item):
    return {v["id"]: v for v in psvc.for_item(db, item)}


def _end(db, item, outcome):
    dsvc.on_outcome(db, item, outcome)
    db.commit()


def _cells(db, item):
    dsvc.forget_measured_cache()
    return {(c["model"], c["capability"]): c["quality"]
            for c in dsvc.measured(db, item.project_id) if c["layer"] == "project"}


def test_the_pieces_are_on_the_ledger_when_the_block_is_claimed(db, held):
    item, _planner, _ref = held
    rows = db.scalars(select(BlockPiece).where(BlockPiece.item_id == item.id)).all()
    assert {(r.piece, r.state, tuple(r.touchpoints)) for r in rows} == {
        ("P1", "waiting", (MODEL,)), ("P2", "waiting", (SCHEMA,)), ("P3", "waiting", (DOC,))}
    # Nothing was attempted, and that is not a tier, a model or a zero.
    assert all(v["tier"] is v["model"] is v["tokens_in"] is None for v in _views(db, item).values())


def test_a_piece_keeps_its_own_tier_model_attempts_tokens_and_outcome(db, held):
    item, _planner, ref = held
    told = psvc.report(db, item, [
        _sub("P1", "a1", tokens_in=100, tokens_out=20, commit="c1"),
        _sub("P2", "b1", "returned", reason="stopped: api.py", tokens_in=7, tokens_out=1),
        _sub("P2", "b2", "running", tier="frontier", model="sonnet")])
    assert told["counts"] == {"done": 1, "running": 1, "waiting": 1}
    seen = _views(db, item)
    assert (seen["P1"]["tier"], seen["P1"]["model"], seen["P1"]["tokens_in"],
            seen["P1"]["tokens_out"], seen["P1"]["commits"], seen["P1"]["key"]) == (
        "cheap", "haiku", 100, 20, ["c1"], f"{ref}/P1")
    assert (seen["P2"]["tier"], seen["P2"]["model"], seen["P2"]["attempts"],
            seen["P2"]["tokens_reported"]) == ("frontier", "sonnet", 2, 1)
    assert seen["P1"]["outcome"] is None
    _end(db, item, "signed_off")
    assert {(v["state"], v["outcome"]) for v in _views(db, item).values()} == {
        ("done", "signed_off")}
    closed = db.scalars(select(BlockPiece).where(BlockPiece.item_id == item.id)).all()
    assert all(r.closed_at is not None for r in closed)


def test_cells_come_from_pieces_and_not_from_the_block(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [
        _sub("P1", "a1", tokens_in=100, tokens_out=20), _sub("P2", "b1", "returned", reason="no"),
        {"piece": "P2", "id": "sha", "by": "parent", "state": "done", "commit": "sha"}])
    assert db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.outcome == "signed_off")).all() == [], "nobody has signed it off yet"
    _end(db, item, "signed_off")
    cells = _cells(db, item)
    assert cells[("haiku", "A4")] == {"value": 1.0, "n": 1}      # P1, the model
    assert cells[("haiku", "B5")] == {"value": 0.0, "n": 1}      # P2 as haiku left it
    assert cells[("opus", "B5")] == {"value": 1.0, "n": 1}       # P2 as the parent built it
    # The block touches the model file too. Its parent did not build that piece.
    assert ("opus", "A4") not in cells
    assert dsvc.finished_by_model(db, item.project_id) == {
        ("anthropic", "haiku"): {"runs": 2, "signed_off": 1},
        ("anthropic", "opus"): {"runs": 1, "signed_off": 1}}
    # The weekly rollup, which the org and platform layers are built from, agrees.
    harness.roll(db, item.project_id)
    rolled = {(r.model, r.capability): (r.finished, r.signed_off)
              for r in db.scalars(select(HarnessRollup))}
    assert rolled[("haiku", "A4")] == (1, 1) and ("opus", "A4") not in rolled


def test_a_finished_piece_built_again_is_not_a_signed_off_attempt(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [_sub("P1", "a1")])
    _end(db, item, "bounced")
    assert _views(db, item)["P1"]["state"] == "done", "a bounce does not reopen a finished piece"
    psvc.report(db, item, [_sub("P1", "a2", model="sonnet")])
    _end(db, item, "signed_off")
    assert [a["outcome"] for a in _views(db, item)["P1"]["history"]] == ["bounced", "signed_off"]
    cells = _cells(db, item)
    assert cells[("haiku", "A4")]["value"] == 0.0 and cells[("sonnet", "A4")]["value"] == 1.0


def test_an_ending_that_is_not_about_the_model_is_in_no_cell_and_keeps_its_tokens(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [
        _sub("P1", "a1", "returned", attributed=False, tokens_in=50, tokens_out=5),
        _sub("P2", "b1", "running")])
    _end(db, item, "released")
    seen = _views(db, item)
    assert (seen["P1"]["state"], seen["P2"]["state"]) == ("waiting", "waiting")
    assert _cells(db, item) == {}
    assert dsvc.item_spend(db, item.id)["item_tokens"] == 55


def test_an_attempt_the_server_cut_off_can_still_finish_and_counts_once(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [_sub("P1", "a1", "running")])
    _end(db, item, "released")
    psvc.report(db, item, [_sub("P1", "a1", tokens_in=9, tokens_out=1)])
    assert _views(db, item)["P1"]["state"] == "done"
    _end(db, item, "signed_off")
    rows = db.scalars(select(AttemptTelemetry).where(AttemptTelemetry.piece_id.is_not(None))).all()
    assert [(r.outcome, r.grain, r.tokens_in) for r in rows] == [("signed_off", "piece", 9)]


def test_the_same_report_twice_is_one_attempt_and_a_null_erases_nothing(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [_sub("P1", "a1", tokens_in=3, tokens_out=4)])
    told = psvc.report(db, item, [_sub("P1", "a1"), _sub("P9", "z")])
    assert told["changed"] == [] and told["unknown"] == ["P9"]
    assert (_views(db, item)["P1"]["attempts"], _views(db, item)["P1"]["tokens_in"]) == (1, 3)


def test_a_commit_read_from_another_checkout_is_not_a_second_attempt(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [_sub("P1", "a1", commit="c1")])
    psvc.report(db, item, [_sub("P1", "c1", commit="c1")])
    assert [a["id"] for a in _views(db, item)["P1"]["history"]] == ["a1"]


def test_a_report_after_the_sign_off_completes_the_record_and_reopens_nothing(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [_sub("P1", "a1", "running")])
    item.status = "done"
    _end(db, item, "signed_off")
    psvc.report(db, item, [_sub("P1", "a1"), _sub("P2", "b1")])
    seen = _views(db, item)
    assert [(seen[p]["state"], seen[p]["outcome"], seen[p]["history"][-1]["outcome"])
            for p in ("P1", "P2")] == [("done", "signed_off", "signed_off")] * 2


@pytest.mark.parametrize("bad", [
    {"piece": "P1"}, {"piece": "P1", "id": "a", "state": "finished"},
    {"piece": "P1", "id": "a", "state": "done", "tier": "free"}, "P1"])
def test_a_report_that_cannot_be_read_is_refused(db, held, bad):
    with pytest.raises(psvc.PieceError):
        psvc.report(db, held[0], [bad])


def test_a_plain_item_has_no_pieces_and_its_attempt_still_counts(client, auth, key, db, proj):
    ref = _mcp(client, key, "create_item", {"title": "plain", "touchpoints": [MODEL]})["id"]
    item = db.get(Item, keys.resolve_item(db, ref))
    assert client.get(f"/api/items/{ref}/pieces", headers=auth).json() == {
        "item": ref, "pieces": None, "counts": None}
    assert "pieces" not in _mcp(client, key, "get_item_details", {"id": ref})
    with pytest.raises(psvc.PieceError):
        psvc.report(db, item, [_sub("P1", "a1")])
    who = _mcp(client, key, "register_agent", {
        "label": "x", "branch": "gb/t", "capabilities": {"vendor": "v", "model": "m"}})["agent_id"]
    db.add(Delegation(id="dlg_x", project_id=proj, item_id=item.id, delegated_by=who,
                      agent_id=who, lane="backend", requested_tier="cheap",
                      declared_model="m", claimed_at=datetime.now(timezone.utc)))
    db.flush()
    _end(db, item, "signed_off")
    assert _cells(db, item)[("m", "A4")] == {"value": 1.0, "n": 1}


def test_the_item_page_and_the_tool_read_the_same_pieces(client, auth, key, db, held):
    item, _planner, ref = held
    psvc.report(db, item, [_sub("P1", "a1")])
    db.commit()
    page = client.get(f"/api/items/{ref}/pieces", headers=auth).json()
    assert page["counts"] == {"done": 1, "running": 0, "waiting": 2}
    assert page["pieces"] == _mcp(client, key, "get_item_details", {"id": ref})["pieces"]


def test_a_block_whose_record_cannot_be_read_is_a_block_with_no_known_pieces(client, key, db):
    ref = _mcp(client, key, "create_item", {"title": "torn"})["id"]
    item = db.get(Item, keys.resolve_item(db, ref))
    for text in ("```block\nnot json\n```", "```block\n{", '```block\n{"pieces": [1, 2]}\n```'):
        item.description = text
        assert blocks.is_block(text) and psvc.for_item(db, item) == []
    one = blocks.record({"pieces": [{"id": "P1", "job": "j"}]})
    assert not blocks.is_block(one) and not blocks.is_block("see `block` and ```blocks")


def test_the_drain_route_records_pieces_and_refuses_a_bad_report(client, key, db, held):
    item, planner, ref = held
    seat = _mcp(client, key, "mint_enrolment", {"agent_id": planner, "role": "worker"})
    assert seat
    from app.models import Enrolment
    db.add(Enrolment(id="enr_x", code_hash="h", role="worker", project_id=item.project_id,
                     minted_by=planner, item_id=item.id,
                     expires_at=datetime.now(timezone.utc)))
    db.commit()

    def post(pieces):
        return client.post("/api/fleet/observations", headers={"X-API-Key": key}, json={
            "item_id": ref, "kind": "pieces", "pieces": pieces})

    got = post([_sub("P1", "a1")])
    assert got.status_code == 200, got.text
    assert got.json()["counts"] == {"done": 1, "running": 0, "waiting": 2}
    db.expire_all()
    assert _views(db, items_svc.get_item(db, ref))["P1"]["state"] == "done"
    assert post([{"piece": "P1"}]).status_code == 422


@pytest.mark.parametrize("prefix", ["", "needs_tier=frontier: "])
def test_a_bounce_takes_only_the_pieces_it_names_back_to_waiting(db, held, prefix):
    """GRPH-2839 reopens the named pieces on the branch. The ledger says the same."""
    item, _planner, _ref = held
    done = [_sub("P1", "a1", commit="c1"), _sub("P2", "b1", commit="c2")]
    psvc.report(db, item, done)
    item.bounce_reason = f"{prefix}Pieces: P2\nthe field is missing"
    _end(db, item, "bounced")
    seen = _views(db, item)
    assert [seen[p]["state"] for p in ("P1", "P2", "P3")] == ["done", "waiting", "waiting"]
    assert [seen[p]["history"][0]["outcome"] for p in ("P1", "P2")] == [None, "bounced"]
    # The drain posts the old attempt again with a fact it lacked: still not built again.
    psvc.report(db, item, [{**done[1], "tokens_in": 5}])
    assert _views(db, item)["P2"]["state"] == "waiting"
    psvc.report(db, item, [_sub("P2", "b2", commit="c3")])
    _end(db, item, "signed_off")
    seen = _views(db, item)
    assert [a["outcome"] for a in seen["P2"]["history"]] == ["bounced", "signed_off"]
    assert [a["outcome"] for a in seen["P1"]["history"]] == ["signed_off"]


def test_a_bounce_that_names_no_piece_leaves_them_done(db, held):
    item, _planner, _ref = held
    psvc.report(db, item, [_sub("P1", "a1", commit="c1")])
    item.bounce_reason = "CI is red"
    _end(db, item, "bounced")
    assert _views(db, item)["P1"]["state"] == "done"
