"""A split section's remainder is ordered by its text, not by where it was appended.

GRPH-3737. `decompose_prd` files a piece and a remainder that share files. The remainder
was always last in the split list, so a piece holding the section's *last* bullets linked
the earlier remainder as waiting on it — on GRPH-P176 "Decide the possible cause" the
rule table waited on the limits that apply to it. When nothing in the section says which
comes first, the part whose text comes first is built first; a dependency the text states
or the caller gives in `add_links` still wins over that order.

Sabotage: pass no `positions` to `_split_file_deps` from the dry-run assembly or from
`_file_split`; the P176 case links the remainder to the late piece again. Feed every
stated pair into `_split_file_deps` whether or not the pieces share a file; the bare
"requires review" case grows a dependency.
"""
from sqlalchemy import select

from app.services import prds as prd_svc
from tests.decompose_call import decompose, decompose_mcp
from tests.prd_approve import approve_id

# The "Decide the possible cause" section of GRPH-P176, with the paths its filed tasks
# carry. The table and the rule paragraph are the early remainder; the last bullets are
# the late piece.
_P176_BODY = """# Why a gap happened

## Decide the possible cause

<!-- buildable -->

What the work should have carried is fixed per kind of gap: for a part or connection, the spec that describes it; for a label, the security labels. It counts as mentioned when the text cites the spec by its id or slug, or uses the label words the diagram format defines.

| The PRD section | Any of the PRD's tickets | The instructions | Possible cause |
|---|---|---|---|
| does not mention it | do not mention it | not needed | PRD gap: left out |
| mentions it | do not mention it | not needed | PRD gap: lost when it was split into tickets |
| mentions it, or a rule in force asks for it | mention it | do not mention it | Prompt issue |
| mentions it | mention it | mention it | None. The trail says the agent was told |

- A prompt issue is shown only when two or more tickets missed the same thing. One miss is shown in the trail without the tag.
- A trail with an unknown step gives no cause.
- A gap has at most one possible cause.

## Acceptance

### Decide the possible cause
- Every row of the table gives its result. A test covers each row on both database engines.
- One ticket that missed something gives no prompt issue tag, and two do. A test asserts both.
- A trail with any unknown step gives no cause and names the missing step, and the Specs page counts it. A test removes each step in turn.
"""

_SHARED = ["backend/app/services/spec_causes.py"]


def _p176(client, auth, monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Why a gap happened",
                                         "body": _P176_BODY},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    return prd, next(p for p in dry["proposals"]
                     if p["section"] == "Decide the possible cause")


def _filed(client, auth, prd, section, headings, **extra):
    approve_id(prd["id"])
    key = client.post("/api/api-keys", json={"name": "remainder-order",
                                             "project_id": "core"},
                      headers=auth).json()["plaintext"]
    return decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {section: headings},
        "touchpoints": {section: _SHARED},
        **extra,
    })["structuredContent"]


def _items(db, created, section):
    rows = [db.get(prd_svc.items_svc.Item, i) for i in created]
    return [r for r in rows if r is not None and r.prd_section == section]


def test_a_late_piece_waits_for_the_earlier_remainder_on_grph_p176(
        client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.models import Item, Link

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Why a gap happened",
                                         "body": _P176_BODY},
                      headers=auth).json()
    from app.db import SessionLocal as _S
    db = _S()
    try:
        dry = prd_svc.decompose(
            db, prd_svc.get_prd(db, prd["id"]),
            touchpoints={"Decide the possible cause": _SHARED})
    finally:
        db.close()
    section = next(p for p in dry["proposals"]
                   if p["section"] == "Decide the possible cause")
    subs = {s["heading"]: s for s in section["sub_items"]}
    assert "remainder" in subs
    late = next(h for h in subs if h != "remainder")
    assert subs[late]["depends_on_piece"] == "remainder"
    assert subs["remainder"]["depends_on_piece"] is None

    made = _filed(client, auth, prd, "Decide the possible cause", [late])
    db = SessionLocal()
    try:
        rows = _items(db, made["created"], "Decide the possible cause")
        by_rem = next(r for r in rows if r.title.endswith("— remainder"))
        piece = next(r for r in rows if r.id != by_rem.id)
        ids = {piece.id, by_rem.id}
        deps = list(db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids))))
        assert {(l.a, l.b) for l in deps} == {(piece.id, by_rem.id)}
    finally:
        db.close()


def _body(pieces: list[tuple[str, str]], extra_clauses: list[str] = ()) -> str:
    work = "\n".join(f"### {heading}\n{text}"
                     for heading, text in pieces)
    acceptance = "\n".join(
        f"### {heading}\n- {heading.lower()} is done\n- {heading.lower()} is tested"
        for heading, _text in pieces)
    extra = "\n".join(f"- {c}" for c in extra_clauses)
    return (f"# Split Spec\n\n## Work\n{work}\n\n## Acceptance criteria\n"
            f"{acceptance}\n{extra}\n")


def _split_prd(client, auth, body, **kwargs):
    prd = client.post("/api/prds", json={"title": "Split Spec", "body": body},
                      headers=auth).json()
    approve_id(prd["id"])
    key = client.post("/api/api-keys", json={"name": "remainder-syn",
                                             "project_id": "core"},
                      headers=auth).json()["plaintext"]
    return prd, key


def test_an_early_piece_keeps_the_remainder_waiting_on_it(client, auth):
    from app.db import SessionLocal
    from app.models import Link

    body = _body([
        ("Early work", "do the early work in `backend/app/work.py`"),
        ("Later work", "do the later work in `backend/app/work.py`"),
    ], extra_clauses=["Nothing else changes"])
    prd, key = _split_prd(client, auth, body)
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Work": ["Early work", "Later work"]},
    })["structuredContent"]
    assert made["split_remainders"], made
    db = SessionLocal()
    try:
        rows = _items(db, made["created"], "Work")
        by_rem = next((r for r in rows if r.title.endswith("— remainder")), None)
        assert by_rem is not None, [r.title for r in rows]
        pieces = [r for r in rows if r.id != by_rem.id]
        ids = {r.id for r in rows}
        deps = {(l.a, l.b) for l in db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids)))}
        # The remainder comes later in the text than every piece, so it still waits.
        assert {r.id for r in pieces}
        assert any(a == by_rem.id for a, _b in deps)
        assert not any(b == by_rem.id for _a, b in deps)
    finally:
        db.close()


def test_a_dependency_the_text_states_wins_over_text_order(client, auth):
    from app.db import SessionLocal
    from app.models import Link

    body = _body([
        ("Alpha", "Alpha builds on Beta in `backend/app/work.py`"),
        ("Beta", "do the beta in `backend/app/work.py`"),
    ])
    prd, key = _split_prd(client, auth, body)
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Work": ["Alpha", "Beta"]},
    })["structuredContent"]
    db = SessionLocal()
    try:
        rows = {r.title.split(" — ")[-1]: r for r in _items(
            db, made["created"], "Work")}
        alpha, beta = rows["Alpha"], rows["Beta"]
        ids = {alpha.id, beta.id}
        deps = {(l.a, l.b) for l in db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids)))}
        assert deps == {(alpha.id, beta.id)}
    finally:
        db.close()


def test_a_bare_word_in_prose_states_no_piece_dependency():
    """"requires review" is not a dependency on a piece headed Review (GRPH-2767).

    The same for "after tests" / Tests and "needs data" / Data. A heading has to be
    cited as a heading. A stated pair also does not link two pieces that share no file;
    it only chooses the direction when they do.
    """
    phrases = (
        ("This requires review by a person.", "Review"),
        ("Show the table after tests pass", "Tests"),
        ("The page needs data from the store.", "Data"),
    )
    for prose, heading in phrases:
        subs = [
            {"heading": "Work", "_gbody": prose, "_text_pos": 0},
            {"heading": heading, "_gbody": f"the {heading.lower()} piece", "_text_pos": 80},
        ]
        assert prd_svc._piece_stated_pairs(subs) == [], (prose, heading)
    assert prd_svc._split_file_deps(
        [["a.py"], ["b.py"]], positions=[0, 80], stated=[(0, 1)]) == []
    # Shared file: the stated direction wins over text order (0 is earlier).
    assert prd_svc._split_file_deps(
        [["work.py"], ["work.py"]], positions=[0, 80], stated=[(0, 1)]) == [(0, 1)]
    cited = [
        {"heading": "Alpha", "_gbody": "Alpha builds on Beta.", "_text_pos": 0},
        {"heading": "Beta", "_gbody": "do the beta", "_text_pos": 40},
    ]
    assert prd_svc._piece_stated_pairs(cited) == [(0, 1)]


def test_requires_review_does_not_depend_on_a_piece_headed_review(client, auth):
    """Prose that says "requires review" next to a piece headed Review links nothing.

    The pieces share no file, so text order links nothing either. The only dependency
    this sentence could add is the false one.
    """
    from app.db import SessionLocal
    from app.models import Link

    body = _body([
        ("Cause", "This requires review by a person. Do it in `backend/app/cause.py`"),
        ("Review", "Show the decision in `backend/app/review.py`"),
    ])
    prd, key = _split_prd(client, auth, body)
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Work": ["Cause", "Review"]},
    })["structuredContent"]
    db = SessionLocal()
    try:
        rows = {r.title.split(" — ")[-1]: r for r in _items(
            db, made["created"], "Work")}
        cause, review = rows["Cause"], rows["Review"]
        ids = {cause.id, review.id}
        deps = {(l.a, l.b) for l in db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids)))}
        assert deps == set()
    finally:
        db.close()


def test_a_cited_heading_does_not_link_pieces_that_share_no_file(client, auth):
    """A real citation chooses a direction only when the pieces share a file.

    "Alpha builds on Beta" is a stated dependency. Alpha and Beta edit different
    files, so they keep the semantic split link and no dependency.
    """
    from app.db import SessionLocal
    from app.models import Link

    body = _body([
        ("Alpha", "Alpha builds on Beta. Do it in `backend/app/alpha.py`"),
        ("Beta", "do the beta in `backend/app/beta.py`"),
    ])
    prd, key = _split_prd(client, auth, body)
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Work": ["Alpha", "Beta"]},
    })["structuredContent"]
    db = SessionLocal()
    try:
        rows = {r.title.split(" — ")[-1]: r for r in _items(
            db, made["created"], "Work")}
        alpha, beta = rows["Alpha"], rows["Beta"]
        ids = {alpha.id, beta.id}
        deps = {(l.a, l.b) for l in db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids)))}
        assert deps == set()
        sem = {(l.a, l.b) for l in db.scalars(select(Link).where(
            Link.type == "semantic", Link.a.in_(ids), Link.b.in_(ids)))}
        assert sem
    finally:
        db.close()


def test_requires_review_does_not_override_text_order(client, auth):
    """The same sentence does not reverse text order when the pieces share a file.

    Cause is earlier. Review waits on Cause. Reading "requires review" as a dependency
    on the Review piece would build Cause after Review.
    """
    from app.db import SessionLocal
    from app.models import Link

    body = _body([
        ("Cause", "This requires review by a person. Do it in `backend/app/work.py`"),
        ("Review", "Show the decision in `backend/app/work.py`"),
    ])
    prd, key = _split_prd(client, auth, body)
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Work": ["Cause", "Review"]},
    })["structuredContent"]
    db = SessionLocal()
    try:
        rows = {r.title.split(" — ")[-1]: r for r in _items(
            db, made["created"], "Work")}
        cause, review = rows["Cause"], rows["Review"]
        ids = {cause.id, review.id}
        deps = {(l.a, l.b) for l in db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids)))}
        assert deps == {(review.id, cause.id)}
    finally:
        db.close()


def test_a_dependency_the_caller_adds_wins_over_text_order(client, auth):
    from app.db import SessionLocal
    from app.models import Link

    body = _body([
        ("Alpha", "do the alpha in `backend/app/work.py`"),
        ("Beta", "do the beta in `backend/app/work.py`"),
    ])
    prd, key = _split_prd(client, auth, body)
    made = decompose_mcp(client, key, {
        "prd_id": prd["id"], "create": True,
        "splits": {"Work": ["Alpha", "Beta"]},
        "add_links": [{"section": "Work — Alpha",
                       "depends_on": "Work — Beta"}],
    })["structuredContent"]
    db = SessionLocal()
    try:
        rows = {r.title.split(" — ")[-1]: r for r in _items(
            db, made["created"], "Work")}
        alpha, beta = rows["Alpha"], rows["Beta"]
        ids = {alpha.id, beta.id}
        deps = {(l.a, l.b) for l in db.scalars(select(Link).where(
            Link.type == "dependency", Link.a.in_(ids), Link.b.in_(ids)))}
        assert deps == {(alpha.id, beta.id)}
    finally:
        db.close()
