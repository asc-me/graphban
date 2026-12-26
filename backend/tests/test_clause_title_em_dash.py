"""An acceptance clause naming an em-dash heading lands on that section (GRPH-2018).

`_clause_title_pattern` joined heading words on spaces, hyphens, underscores and
slashes, while `_heading_matcher` had been widened to en and em dashes (GRPH-2011).
A flat clause that wrote "S1 — Per-job decider resolution" verbatim matched only the
shorter "Decider resolution" heading, so it landed on the wrong section.
"""
from app.services import prds as prd_svc
from tests.decompose_call import decompose

_S1 = "7. S1 — Per-job decider resolution"
_S2 = "8. S2 — Decider resolution cache"
_S3 = "9. Decider resolution"
_CLAUSE = "the S1 — Per-job decider resolution survives a restart"

_BODY = (
    "# Decider\n\n"
    f"## {_S1}\nEach job resolves its own decider.\n\n"
    f"## {_S2}\nResolved deciders are cached.\n\n"
    f"## {_S3}\nHow a decider is chosen at all.\n\n"
    "## Acceptance\n"
    f"- {_CLAUSE}\n"
)


def test_the_clause_pattern_matches_across_an_em_dash():
    pat = prd_svc._clause_title_pattern(_S1)
    m = pat.search(f"Depends on {_S1}.")
    assert m is not None and m.group(0) == "S1 — Per-job decider resolution"
    assert pat.search("S1 – Per-job decider resolution")  # en dash too
    # The join is the one `_heading_matcher` uses, so the two cannot drift again.
    assert prd_svc._heading_matcher(_S1).pattern == pat.pattern


def test_a_one_word_title_still_has_no_length_floor():
    pat = prd_svc._clause_title_pattern("2. API")
    assert pat.search("the API answers") and not pat.search("a rapid answer")


def test_decompose_attributes_an_em_dash_clause_to_its_section(client, auth):
    prd = client.post("/api/prds", json={"title": "Decider", "body": _BODY},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert _CLAUSE in by[_S1]["acceptance"]
    assert _CLAUSE not in by.get(_S3, {}).get("acceptance", [])
    assert _CLAUSE not in dry.get("unassigned_clauses", [])
