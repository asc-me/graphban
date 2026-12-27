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


def test_bold_bullets_keep_the_clauses_their_leads_name(client, auth, monkeypatch):
    """The section is a list too, but its pieces are the bold ones: a backticked status
    both bullets mention is not a command that takes a clause off the piece leading it."""
    body = (
        "- **Lease expiry.** An expired lease records who held it and frees `next`.\n"
        "- **Queue page.** The page lists items whose status is `next`, oldest first.\n"
        "- **Export.** The export writes one row per item."
    )
    clauses = [
        "Lease expiry: an expired lease returns the item to `next`",
        "Queue page: an item in `next` is listed once",
        "Export: one row is written per item",
    ]
    p = _commands(client, auth, monkeypatch, body, clauses)
    assert {s["heading"]: s["acceptance"] for s in p["sub_items"]} == {
        "Lease expiry": clauses[:1], "Queue page": clauses[1:2], "Export": clauses[2:]}


def test_one_bold_bullet_mentioning_a_status_does_not_take_anothers_clause(
        client, auth, monkeypatch):
    body = (
        "- **Lease expiry.** An expired lease records who held it.\n"
        "- **Queue page.** The page lists items whose status is `next`, oldest first.\n"
        "- **Export.** The export writes one row per item."
    )
    clauses = [
        "Lease expiry: an expired lease returns the item to `next`",
        "Queue page: the oldest item is listed first",
        "Export: one row is written per item",
    ]
    p = _commands(client, auth, monkeypatch, body, clauses)
    assert {s["heading"]: s["acceptance"] for s in p["sub_items"]} == {
        "Lease expiry": clauses[:1], "Queue page": clauses[1:2], "Export": clauses[2:]}


def _p152(client, auth, monkeypatch) -> dict:
    """GRPH-P152's dry run by section, over its frozen approved body."""
    from app.db import SessionLocal
    from tests.test_decompose_corpus import CORPUS, read_corpus

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    _id, _version, body = read_corpus(CORPUS / "GRPH-P152.md")
    prd = client.post("/api/prds", json={"title": "Compliance scanners", "body": body},
                      headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]))
    finally:
        db.close()
    return {p["section"].split(".")[0]: p for p in out["proposals"]}


def test_named_bullets_after_prose_are_one_piece_each(client, auth, monkeypatch):
    """GRPH-3160. The prose is each piece's context, not a piece.

    Sabotage: split a list only when it is the section's one paragraph.
    """
    p = _p152(client, auth, monkeypatch)["S2"]
    assert p["split_refused"] == ""
    assert [s["heading"] for s in p["sub_items"]] == [
        "part 1: secrets: working tree and history. The",
        "part 2: inventory: produces the dependency inventory with",
        "part 3: config: reads infrastructure and container files",
        "part 4: branchprotection: reads the protection rules and",
    ]
    for sub, bullet in zip(p["sub_items"], (
            "The first run reads the full history", "There is no public or static URL",
            "TLS on listeners", "A rate limit or an unavailable forge is"), strict=True):
        assert "One script per category that a box runs" in sub["description"]
        assert "deferred to the builder" in sub["description"]
        assert [s["heading"] for s in p["sub_items"] if bullet in s["description"].split(
            "## Acceptance")[0]] == [sub["heading"]]


def test_each_named_list_clause_is_on_the_scanner_it_is_about(client, auth, monkeypatch):
    """All 16 clauses of S2: the bullet each is about, every bullet for one about them all.

    Sabotage: drop the quantifier branch of `place_on_named_list`, or its own-word one.
    """
    p = _p152(client, auth, monkeypatch)["S2"]
    every = ["secrets", "inventory", "config", "branchprotection"]
    want = {
        "Each script, run on a fixture": every,
        "With its tool absent, each records": every,
        "A second `secrets` run": ["secrets"],
        "The dependency inventory can be downloaded": ["inventory"],
        "After a second complete run, a link": ["inventory"],
        "A package used in two places": ["inventory"],
        "A failed or never-made download": ["inventory"],
        "An explicitly disabled encryption setting": ["config"],
        "In each category, a tool whose output": every,
        "A `secrets` run after a merge": ["secrets"],
        "An inventory entry of an unrecognised type": ["inventory"],
        "A repository with no recognised configuration file": ["config"],
        "`branch_protection` on a remote": ["branchprotection"],
        "`branch_protection` with no forge credential": ["branchprotection"],
        "A credential that fails partway": ["branchprotection"],
        "No script writes a secret's value": every,
    }
    got: dict[str, list[str]] = {}
    for sub in p["sub_items"]:
        for clause in sub["acceptance"]:
            got.setdefault(clause, []).append(sub["heading"].split(": ")[1])
    assert len(got) == 16
    assert {next(k for k in want if c.startswith(k)): on for c, on in got.items()} == want


def test_a_for_each_clause_goes_with_its_siblings_not_alone(client, auth, monkeypatch):
    p = _p152(client, auth, monkeypatch)["S1"]
    proof = "For each, a test is broken on purpose and the break is recorded."
    assert len(p["sub_items"]) >= 2
    for sub in p["sub_items"]:
        assert proof in sub["acceptance"] and len(sub["acceptance"]) >= 2, sub["heading"]


def test_a_for_each_clause_also_rides_on_a_remainder(client, auth, monkeypatch):
    clauses = [*_CLAUSES, "For each, a test is broken on purpose"]
    p = _commands(client, auth, monkeypatch, _LIST, clauses)
    assert p["sub_items"][-1]["remainder"]
    assert all(s["acceptance"][-1] == clauses[-1] and len(s["acceptance"]) >= 2
               for s in p["sub_items"])


def test_a_list_of_one_line_fields_after_prose_is_not_split_per_bullet():
    body = (
        "A row carries these fields. The console reads them.\n\n"
        "- `shelf`: one of three values.\n- `holder`: the box or the org."
    )
    assert prd_svc.named_list_split(body) == ("", [])


def test_a_named_list_is_split_with_or_without_a_blank_line_before_it():
    bullets = ("- `adopt`: names the project. It asks once.\n"
               "- `doctor`: lists failures. It counts passes.")
    for gap in ("\n", "\n\n"):
        intro, pieces = prd_svc.named_list_split(f"One command each.{gap}{bullets}")
        assert intro == "One command each." and len(pieces) == 2
        assert prd_svc.named_list_split(f"The commands are:{gap}{bullets}") == ("", [])


def test_a_word_only_a_table_lists_is_not_the_file_of_that_name(client, auth):
    """P152's category `secrets` is a table value, not `security/secrets.py` (GRPH-3160).

    The same word in the section's prose still places the file, when the prose also says
    where that file lives. The table's note backticks `security`, another category, and
    that is not the place (GRPH-3169).
    """
    from app.db import SessionLocal
    from tests.test_decompose_corpus import CORPUS, read_corpus, seed_repo_graph

    path = "backend/app/security/secrets.py"
    _id, _version, body = read_corpus(CORPUS / "GRPH-P152.md")
    table = prd_svc.section_bodies(body)["Categories and the controls they evidence"]
    prd = client.post("/api/prds", json={"title": "Scanners", "body": body},
                      headers=auth).json()
    seed_repo_graph(prd["project_id"])
    db = SessionLocal()
    try:
        row = prd_svc.get_prd(db, prd["id"])
        listed = prd_svc.propose_touchpoints(db, row, "Categories", table)
        value = prd_svc.propose_touchpoints(
            db, row, "Categories", f"{table}\n\nChange `secrets` to encrypt each value.")
        named = prd_svc.propose_touchpoints(
            db, row, "Categories",
            f"{table}\n\nChange `secrets` in the security package to encrypt each value.")
    finally:
        db.close()
    assert path not in [e["path"] for e in listed]
    assert path not in [e["path"] for e in value]
    assert path in [e["path"] for e in named]
