"""A section's caller-supplied touchpoints reach every piece of its split.

GRPH-2123, found decomposing GRPH-P110 on 2026.12.8 (dry run, 2026-12-02). With
`touchpoints={"Install command": [...], "Failure modes": [...]}` only the remainder got
the paths; every named piece ("The env file is never rewritten once it exists", "Binds
to this computer only", "What counts as an existing install") came back with
`touchpoints: []`. Without the override the same pieces inherited the inferred section
paths, so passing touchpoints made the pieces worse: a piece with no touchpoints cannot
open a PR. And a clause the remainder carried was still listed in `unplaced_clauses`.
"""
from app.services import prds as prd_svc
from tests.test_decompose_split_clauses import _FAILURES, _INSTALL, _P110_BODY

_GIVEN = {
    _INSTALL: ["cli/src/gban/server.py", "cli/tests/test_server_install.py"],
    _FAILURES: ["cli/src/gban/server.py", "cli/tests/test_server_failures.py"],
}


def _proposals(client, auth, monkeypatch, touchpoints):
    from app.db import SessionLocal

    # No embedder in the test: the semantic touchpoint tier proposes nothing.
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "P110", "body": _P110_BODY},
                      headers=auth).json()
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), touchpoints=touchpoints)
    finally:
        db.close()
    return {p["section"]: p for p in out["proposals"]}


def test_every_piece_of_a_split_inherits_the_given_section_touchpoints(client, auth, monkeypatch):
    """Named pieces and the remainder all carry the caller's paths, marked inherited."""
    props = _proposals(client, auth, monkeypatch, _GIVEN)
    for section in (_INSTALL, _FAILURES):
        p = props[section]
        subs = p["sub_items"]
        assert subs, (section, p["split_refused"])
        named = [s for s in subs if not s.get("remainder")]
        assert named and any(s.get("remainder") for s in subs), subs
        for sub in subs:
            assert sub["touchpoints"] == _GIVEN[section], (section, sub["heading"])
            assert "no touchpoints" not in sub["blocker"], (section, sub["heading"])
        for sub in named:
            assert sub["touchpoints_inherited"] is True, (section, sub["heading"])
        # Every given path is on an item, so none is reported unassigned.
        assert p["unassigned_touchpoints"] == []


def test_a_split_with_named_pieces_and_a_remainder_gives_each_the_override(
        client, auth, monkeypatch):
    """The item's shape: two named pieces plus a remainder, all with the given paths."""
    p = _proposals(client, auth, monkeypatch, _GIVEN)[_INSTALL]
    assert [s["heading"] for s in p["sub_items"]] == [
        "The env file is never rewritten once it exists",
        "Binds to this computer only",
        "remainder",
    ]
    for sub in p["sub_items"]:
        assert sub["touchpoints"] == _GIVEN[_INSTALL], sub["heading"]
        assert sub["blocker"] == "", (sub["heading"], sub["blocker"])


def test_no_clause_is_both_on_a_piece_and_unplaced(client, auth, monkeypatch):
    """A clause on any piece, the remainder included, is not listed as unplaced."""
    for given in (_GIVEN, None):
        props = _proposals(client, auth, monkeypatch, given)
        for section in (_INSTALL, _FAILURES):
            p = props[section]
            if not p["sub_items"]:
                continue
            on_pieces = {c for s in p["sub_items"] for c in s["clauses"]}
            assert any(s.get("remainder") for s in p["sub_items"]), section
            assert p["unplaced_clauses"] is not None
            assert not on_pieces & set(p["unplaced_clauses"]), \
                (section, "a clause is both placed and unplaced")
