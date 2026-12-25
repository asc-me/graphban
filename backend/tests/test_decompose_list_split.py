"""An oversized section that is only a list is split one piece per bullet (GRPH-3060)."""
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

_LIST = (
    "- `adopt`: the plan says which project is used.\n"
    "  - the nested line about groups\n"
    "  wrapped adopt text\n"
    "- `doctor`: only failures are listed. `--verbose` shows all.\n"
    "- `seats` and `keys`: live entries are listed."
)
_CLAUSES = [
    # Its words are the doctor bullet's; only the command name makes it adopt's.
    "`gban adopt` shows only failures that are listed",
    "`gban doctor` lists failures first",
    "`gban seats` and `gban keys` list 20 entries",
    "`gban adopt` and `gban doctor` exit codes are unchanged",
    "Nothing secret is printed, `--verbose` or not",
]


def _commands(client, auth, monkeypatch, body, clauses):
    from app.db import SessionLocal

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    text = (f"# Output\n\n## Commands\n\n{body}\n\n## Acceptance\n\n### Commands\n"
            + "".join(f"- {c}\n" for c in clauses))
    prd = client.post("/api/prds", json={"title": "Output", "body": text},
                      headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]),
                                touchpoints={"Commands": ["cli/gban/out.py"]})
    finally:
        db.close()
    return next(p for p in out["proposals"] if p["section"] == "Commands")


def test_one_piece_per_bullet_and_clauses_go_to_the_named_command(client, auth, monkeypatch):
    p = _commands(client, auth, monkeypatch, _LIST, _CLAUSES)
    assert p["split_refused"] == ""
    adopt, doctor, seats, rest = p["sub_items"]
    assert adopt["acceptance"] == [_CLAUSES[0]]
    assert doctor["acceptance"] == [_CLAUSES[1]]
    assert seats["acceptance"] == [_CLAUSES[2]]
    assert rest["remainder"] and rest["acceptance"] == _CLAUSES[3:]
    assert "nested line about groups\n  wrapped adopt text" in adopt["description"]
    assert "nested line" not in doctor["description"]


def test_the_pieces_are_the_top_level_bullets():
    heads = [h for h, _ in prd_svc.section_pieces(_LIST)[1]]
    assert len(heads) == 3 and heads[0].startswith("part 1: adopt"), heads
    assert not prd_svc.one_paragraph_whole(_LIST)


def test_a_list_introduced_by_a_colon_paragraph_stays_one_piece():
    body = f"Each command does this:\n\n{_LIST}"
    assert prd_svc.section_pieces(body)[1] == []
    assert prd_svc.one_paragraph_whole(body)


def test_a_numbered_list_stays_one_piece():
    body = "1. First the claim.\n2. Then the build.\n3. Then review."
    assert prd_svc.section_pieces(body)[1] == []


def test_a_bulleted_section_that_is_not_oversized_is_one_item(client, auth, monkeypatch):
    p = _commands(client, auth, monkeypatch, _LIST, _CLAUSES[:2])
    assert not p["oversized"] and p["sub_items"] == []
