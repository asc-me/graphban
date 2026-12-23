"""Split pieces of one section that share files are ordered, not just related (GRPH-2730).

GRPH-P2's "Diagram blocks" split into two pieces sharing `web/src/lib/markdown.tsx`.
The only link between them was semantic, so the drain built both at once; the later
one conflicted with main and came back for rework, and every dependent waited on it.
Consecutive pieces that share a touchpoint now carry a dependency on the piece before
them, in piece order, in the dry run and at filing.

Sabotage: drop the dependency-link block from `_file_split` (or the `depends_on_piece`
loop from the proposal assembly); the sharing tests go red.
"""
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Agent, Item, Link
from app.services import items as items_svc
from app.services import prds as prd_svc
from tests.prd_approve import approve_id


def _body(pieces: list[tuple[str, str]]) -> str:
    """One oversized section (two clauses per piece beats the clause threshold) whose
    pieces each name the file they edit, so the split distributes rather than copies."""
    work = "\n".join(f"### {heading}\ndo the {heading.lower()} in `{path}`"
                     for heading, path in pieces)
    acceptance = "\n".join(
        f"### {heading}\n- {heading.lower()} is done\n- {heading.lower()} is tested"
        for heading, _path in pieces)
    return f"# Split Spec\n\n## Work\n{work}\n\n## Acceptance criteria\n{acceptance}\n"


def _dry(client, auth, body):
    prd = client.post("/api/prds", json={"title": "Split Spec", "body": body,
                                        "project_id": "core"}, headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return prd, next(p for p in dry["proposals"] if p["section"] == "Work")


def _file(client, auth, prd, headings):
    approve_id(prd["id"])
    key = client.post("/api/api-keys", json={"name": "split-deps", "project_id": "core"},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "decompose_prd", "arguments": {
            "prd_id": prd["id"], "create": True, "splits": {"Work": headings}}},
    }, headers={"X-API-Key": key})
    return r.json()["result"]["structuredContent"]


def _pieces(db, created):
    rows = [db.get(Item, i) for i in created]
    return {r.title.split(" — ")[1]: r for r in rows if r.prd_section == "Work"}


def _quiet(db, keep):
    """The fixture project carries seeded work; park it so only `keep` is in play."""
    keep_ids = {k.id for k in keep}
    for it in db.query(Item).filter(Item.project_id == "core").all():
        if it.id not in keep_ids:
            it.status = "done"
    db.commit()


def _agent(db, n):
    a = Agent(id=f"CORE-SD{n}", project_id="core", number=n, label=f"sd{n}",
              active_role="worker")
    db.add(a)
    db.commit()
    return a.id


def test_split_file_deps_pairs_consecutive_overlaps_only():
    assert prd_svc._split_file_deps([]) == []
    assert prd_svc._split_file_deps([["a.py"]]) == []
    assert prd_svc._split_file_deps([["a.py"], ["b.py"]]) == []
    assert prd_svc._split_file_deps([["a.py"], ["a.py", "b.py"], ["b.py"]]) == [(1, 0), (2, 1)]


def test_pieces_sharing_a_file_depend_on_the_piece_before_them(client, auth):
    prd, work = _dry(client, auth, _body([("One", "backend/app/work.py"),
                                          ("Two", "backend/app/work.py")]))
    assert [s["heading"] for s in work["sub_items"]] == ["One", "Two"]
    assert [s["depends_on_piece"] for s in work["sub_items"]] == [None, "One"]

    made = _file(client, auth, prd, ["One", "Two"])
    db = SessionLocal()
    try:
        pieces = _pieces(db, made["created"])
        one, two = pieces["One"], pieces["Two"]
        deps = db.scalars(select(Link).where(Link.type == "dependency",
                                             Link.a == two.id, Link.b == one.id)).all()
        assert len(deps) == 1
        assert "shares files with" in deps[0].reason
        # The semantic split link stays beside the dependency.
        sem = db.scalars(select(Link).where(Link.type == "semantic",
                                            Link.reason == "split of Work")).all()
        assert {(l.a, l.b) for l in sem} == {(two.id, one.id)}

        _quiet(db, [one, two])
        first = items_svc.claim_next(db, _agent(db, 901), project_id="core")
        assert first is not None and first.id == one.id
        # The drain's ready set does not offer part 2 while part 1 is unfinished.
        assert items_svc.claim_next(db, _agent(db, 902), project_id="core") is None
        one.status = "done"
        db.commit()
        second = items_svc.claim_next(db, _agent(db, 903), project_id="core")
        assert second is not None and second.id == two.id
    finally:
        db.close()


def test_pieces_sharing_no_files_keep_only_the_semantic_link(client, auth):
    prd, work = _dry(client, auth, _body([("One", "backend/app/one.py"),
                                          ("Two", "backend/app/two.py")]))
    assert [s["depends_on_piece"] for s in work["sub_items"]] == [None, None]

    made = _file(client, auth, prd, ["One", "Two"])
    db = SessionLocal()
    try:
        pieces = _pieces(db, made["created"])
        one, two = pieces["One"], pieces["Two"]
        ids = {one.id, two.id}
        links = db.scalars(select(Link).where(Link.a.in_(ids), Link.b.in_(ids))).all()
        assert {l.type for l in links} == {"semantic"}

        # Nothing orders them: a drain may hold both at once.
        _quiet(db, [one, two])
        got = {items_svc.claim_next(db, _agent(db, 901), project_id="core").id,
               items_svc.claim_next(db, _agent(db, 902), project_id="core").id}
        assert got == ids
    finally:
        db.close()


def test_the_dependency_chain_follows_piece_order(client, auth):
    prd, work = _dry(client, auth, _body([("One", "backend/app/work.py"),
                                          ("Two", "backend/app/work.py"),
                                          ("Three", "backend/app/work.py")]))
    assert [s["depends_on_piece"] for s in work["sub_items"]] == [None, "One", "Two"]

    made = _file(client, auth, prd, ["One", "Two", "Three"])
    db = SessionLocal()
    try:
        pieces = _pieces(db, made["created"])
        one, two, three = pieces["One"], pieces["Two"], pieces["Three"]
        ids = {one.id, two.id, three.id}
        deps = db.scalars(select(Link).where(Link.type == "dependency",
                                             Link.a.in_(ids), Link.b.in_(ids))).all()
        # Each piece waits on the one before it, not on the first: a chain, not a fan.
        assert {(l.a, l.b) for l in deps} == {(two.id, one.id), (three.id, two.id)}
    finally:
        db.close()
